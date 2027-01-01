# NSG設計・通信対応・判断記録

[通信要件](network-communication-requirements.md) · [Firewall設計](firewall-policy-design.md) · [実証方法と検証結果の管理](../../testing/network-security-validation.md) · [NSG運用一覧](../../operations/network-security-groups.md) · [NSGにしない基盤通信](platform-communications.md)

本書は初期構築に採用したNSGの通信対応と判断を記録する。定義の正本は[infra/modules/network/nsg/core-rules.json](../../../infra/modules/network/nsg/core-rules.json)のcatalog v6である。証明書用ACAの規則は専用資材で定める。`AzureFirewallSubnet`にはNSGを関連付けない。

`FLOW-...`は通信要件の識別子、`POLICY-...`は拒否・既定規則の設計判断の識別子、規則の設計IDは資材の`designRecordId`である。同じ接続の送信・受信に同じFLOW IDを付ける。拒否規則や既定規則は通信の件数として加算しない。

## 初期設計の前提

- 独立VNet、Azure提供DNS、APIMの外部NTPとWindows管理VMのAzureホスト時刻同期を使用する。企業IP制限は環境の要件に合わせて手動で設定する。企業DNSやハブ＆スポークへの切替は初回受入後に行う。 [企業ネットワークへの接続](../../tips/hub-spoke.md)
- 公開params／configでルールの作成有無、ポート、アドレス種別を切り替えない。サブネットCIDRと構築資源の割当IPを固定規則へ組み込む。
- 同一NSG・同一方向の優先度は120からクライアント要求由来、220からこの基盤固有の内部・保守、320からAzure製品仕様の基盤通信を基準に採番する。撤去した規則の順位に空きがある。帯の先頭20番号を空け、終端カスタムDenyは4096とする。
- 名称は`allow/deny-送信元-用途-ingress`、`allow/deny-宛先-用途-egress`を基本とする。300番台の基盤規則はポート・プロトコルを名称から省き、詳細を規則本体で示す。終端Denyは`deny-any-ingress`／`deny-any-egress`とする。
- gRPC利用環境は初期要件から廃止した。8443 listener、専用TCP／TLS passthroughとgRPC専用許可を再作成しない。HTTPS保守は残す。AppGWの入口確認ヘッダー上書きとAPIMの検査は通常HTTP／HTTPS用として常設する。
- 公開HTTPSはAppGWで終端し、監査中継とPortalへのHTTPS443をFirewall Premiumで検査する。監査中継はVNet内の直接経路でAPIMへ接続する。APIMは資格情報の処理をCredential Brokerへ、対象のモデル操作をPII専用中継へ送り、その他のサービスにはPrivate Endpoint経由で接続する。各経路でTLSと対象サービスの認証・認可を確認する。
- ACAのmanaged environmentは`internal: true`で内部VIPを持つ。Appの`external: true` ingressはその環境の外から内部VIPへ到達させる設定であり、Internet側の業務入口はAppGWで提供する。PortalのコンテナーtargetPort 3000とBrokerの8000はACA内部の転送先で、表の入口80／443やnode portとは別である。

## アドレス参照と公開入力依存

表中の参照名は正本JSONの意味参照であり、実IPを表す記録ではない。送信元ポートは全規則Any。サービスタグの範囲はAzureが管理し、タグの許可はサービスの利用認可を付与しない。

| 参照 | 資材へ組み込む情報 | 依存・範囲 |
| --- | --- | --- |
| `subnet:agw`／`subnet:firewall`／`subnet:apim`／`subnet:portal`／`subnet:management`／`subnet:broker`／`subnet:relay`／`subnet:index`／`subnet:acme`／`subnet:inspection`／`subnet:build` | 各サブネットCIDR | `network.subnetPrefixes`の対応キー。構築するVNet内資源の範囲を表す。 |
| `ip:firewallPublic` | Firewall公開IP | 構築FirewallのPublic IP出力を`/32`化。企業FirewallのIPを受ける公開入力ではない。 |
| `ip:appGatewayPublic` | AppGW公開IP | 構築AppGWのPublic IP出力を`/32`化。 |
| `ip:apim` | APIM内部VIP | 構築APIMのprivate VIP出力を`/32`化。 |
| `ip:portal` | Portal用のACA内部VIP | Portal用環境の`staticIp`出力を`/32`化。 |
| `ip:broker` | Broker用のACA内部VIP | Broker専用環境の`staticIp`出力を`/32`化。 |
| `subnet:pii`／`ip:pii` | PII専用中継のサブネットCIDRと内部VIP | APIMからの送信先はPII専用環境の`staticIp`の`/32`。 |
| `ips:piiLanguage`／`ips:piiCreative`／`ips:piiReceipts` | Language・Creative・検査記録用Cosmos DBのPE NIC全IP | PII専用中継の送信先とPE側の受信先に同じ`/32`一覧を使う。 |
| `cidrs:rdpSources` | 配備するBastionのCIDR、または承認済み既存踏み台のCIDR | `management.accessMode` と `management.rdpSourceCidrs` に従う。 |
| `ip:management` | 管理VM primary private IP | 構築NICの割当IP出力を`/32`化。 |
| `ips:keyVault`／`ips:foundry`／`ips:sql`／`ips:registry` | 対応サービスのPE NIC全IP | 構築PE NICの全IPを重複除去して`/32`化。ACRはregistry／data endpointを漏らさない。 |
| `ips:auditPlatformBlob`／`ips:auditFoundryBlob` | 2つの監査StorageのBlob PE全IP | 構築Blob PE NICの全IPを`/32`化。監査コンテナーの読取認可と別に到達を許可する。 |
| `tag:...` | Azureサービスタグ | 名称・プロトコル・ポートは資材固定。タグのIP集合を公開入力で上書きしない。 |
| `regional-tag:...` | リージョン別Azureサービスタグ | タグ名にAPIMの配置リージョンを付加する。 |
| `literal:*`／`literal:0.0.0.0/0` | Any／全IPv4アドレス | 資材固定。 |

公開TLS用Vaultと証明書Jobの結果Blobは、[証明書用の追加NSG規則](../../../infra/modules/network/nsg/certificate-rules.json)で扱う。AppGWから公開TLS用Vault（`ips:certificateVault`）への送受信、専用Jobから公開TLS用Vault・結果Blob・ACRへの送受信、一時Linuxワーカーと結果Blob（`ips:certificateBlob`）の送受信を、各Private EndpointのIPに限定する。Jobサブネット自身の許可と末尾拒否は[証明書用ネットワーク資材](../../../infra/modules/certificates/certificate-network.bicep)を参照する。

Portal認証とGateway OBOで、各Container AppはAzure Container Appsが提供するマネージドIDのエンドポイントから用途別UAMIのトークンを取得し、Entraで交換する。 [ACAとEntraの通信](network-communication-requirements.md#flow-aca-entra)

規則表の依存欄には、各規則へ入る構築情報を列挙する。基本構成の規則集合は固定であり、依存欄の値が作成スイッチを意味することはない。PEや資源の作成後に動的規則を設定し、終端Denyは必要なAllowが揃った後に設定する。

## 全カスタム規則と通信対応

すべての表で、名前・優先度・方向・プロトコル・ポート・アドレス参照・設計IDは基本構成の正本に対応する。用途と採用理由は通信要件への対応を示し、現在の経路でFirewallを通るかは[通信要件の経路](network-communication-requirements.md)と[Firewall設計](firewall-policy-design.md)で確認する。

### AppGW（`agw`）

#### Inbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 120 | `allow-firewall-public-https-ingress`<br>`N-AGW-IN-01` | `ip:firewallPublic` → `subnet:agw` | TCP／443 | [FLOW-FIREWALL-PUBLIC-APPGW](network-communication-requirements.md#flow-firewall-public-appgw) | FirewallのSNAT後に公開入口へ到達するHTTPS。構築したFirewall公開IPだけを送信元として明示する。 | `ip:firewallPublic`, `subnet:agw` |
| 121 | `allow-client-http-ingress`<br>`N-AGW-IN-02-HTTP` | `literal:0.0.0.0/0` → `subnet:agw` | TCP／80 | [FLOW-CLIENT-HTTP](network-communication-requirements.md#flow-client-http) | 許可された接続元からのHTTPをHTTPSへリダイレクトする。 | `subnet:agw` |
| 122 | `allow-client-https-ingress`<br>`N-AGW-IN-02-HTTPS` | `literal:0.0.0.0/0` → `subnet:agw` | TCP／443 | [FLOW-CLIENT-HTTPS](network-communication-requirements.md#flow-client-https) | 許可された接続元からのAPI／Portal接続をAppGWのTLS終端とWAFで処理する。 | `subnet:agw` |
| 320 | `allow-gateway-manager-ingress`<br>`N-AGW-IN-04` | `tag:GatewayManager` → Any | TCP／65200-65535 | [FLOW-APPGW-GATEWAY-MANAGER](network-communication-requirements.md#flow-appgw-gateway-manager) | 標準AppGW v2の管理基盤通信。GatewayManagerの公式受信要件を維持する。 | 固定literal／Azureタグのみ |
| 321 | `allow-azure-load-balancer-ingress`<br>`N-AGW-IN-05` | `tag:AzureLoadBalancer` → Any | Any／Any | [FLOW-APPGW-LOAD-BALANCER](network-communication-requirements.md#flow-appgw-load-balancer) | Azure Load Balancerの基盤probe。送信元タグを固定し、宛先・ポート・プロトコルはAnyとする採用判断を反映する。 | 固定literal／Azureタグのみ |
| 4096 | `deny-any-ingress`<br>`N-AGW-IN-TERMINAL` | Any → Any | Any／Any | `POLICY-APPGW-IN-DENY` | 列挙した受信許可以外を既定許可より前で拒否する。既定Denyの再作成ではなくカスタム許可集合の終端である。 | 固定literal／Azureタグのみ |

#### Outbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 120 | `allow-relay-https-egress` | `subnet:agw` → 監査用ACAのVIP | TCP／443 | [FLOW-APPGW-APIM](network-communication-requirements.md#flow-appgw-apim) | HTTPSをFirewallで検査してから監査中継へ送る。 | AppGWサブネット、監査VIP |
| 121 | `allow-portal-https-egress`<br>`N-AGW-OUT-03` | `subnet:agw` → `ip:portal` | TCP／443 | [FLOW-APPGW-ACA](network-communication-requirements.md#flow-appgw-aca) | PortalとprobeをACA共有VIPのHTTPS443へ送る。AppGWが再暗号化し、FirewallのTLS検査を経由してACAのHTTPS入口へ接続する。 | `subnet:agw`, `ip:portal` |
| 221 | `allow-public-tls-vault-https-egress` | `subnet:agw` → `ips:certificateVault` | TCP／443 | [FLOW-APPGW-KV](network-communication-requirements.md#flow-appgw-kv) | 公開HTTPSリスナー用の証明書を、専用VaultのPrivate Endpoint経由で読み取る。 | `subnet:agw`, `ips:certificateVault` |

### APIM（`apim`）

#### Inbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 120 | `allow-relay-https-ingress` | `subnet:relay` → `subnet:apim` | TCP／443 | 本文監査中継からAPIMへの直接HTTPS | APIMの業務入口の送信元を中継専用サブネットに限定。中継側の送信先はAPIM内部VIP。 | 中継・APIMサブネット |
| 320 | `allow-api-management-ingress`<br>`N-APIM-IN-03` | `tag:ApiManagement` → `subnet:apim` | TCP／3443 | [FLOW-APIM-MANAGEMENT](network-communication-requirements.md#flow-apim-management) | APIM VNet配置のAzure管理基盤TCP3443。ApiManagementタグにより管理基盤の動的アドレス範囲へ追従する。 | `subnet:apim` |
| 321 | `allow-apim-ratelimits-counter-sync-ingress`<br>`N-APIM-IN-COUNTER` | `subnet:apim` → `subnet:apim` | UDP／4290 | [FLOW-APIM-COUNTER-SYNC](network-communication-requirements.md#flow-apim-counter-sync) | APIMインスタンス間のレート制限counter同期。内部CIDR宛でもAzure製品仕様の通信として300番台に分類する。 | `subnet:apim` |
| 322 | `allow-apim-internal-cache-ingress`<br>`N-APIM-IN-CACHE` | `subnet:apim` → `subnet:apim` | TCP／6381-6383 | [FLOW-APIM-INTERNAL-CACHE](network-communication-requirements.md#flow-apim-internal-cache) | APIMインスタンス間の内部cache通信。TCP6381–6383を製品の基盤依存として明示する。 | `subnet:apim` |
| 323 | `allow-azure-load-balancer-ingress`<br>`N-APIM-IN-04` | `tag:AzureLoadBalancer` → Any | TCP／6390、6391 | [FLOW-APIM-LOAD-BALANCER](network-communication-requirements.md#flow-apim-load-balancer) | Classic APIMの基盤の正常性プローブと個別マシンの正常性監視を許可する。 | 固定literal／Azureタグのみ |
| 4096 | `deny-any-ingress`<br>`N-APIM-IN-TERMINAL` | Any → Any | Any／Any | `POLICY-APIM-IN-DENY` | 監査中継、Azure管理基盤と内部同期の列挙以外の新規受信を拒否する。 | 固定literal／Azureタグのみ |

#### Outbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 120 | `allow-foundry-https-egress`<br>`N-APIM-OUT-01` | `subnet:apim` → `ips:foundry` | TCP／443 | [FLOW-APIM-FOUNDRY](network-communication-requirements.md#flow-apim-foundry) | クライアント要求に基づくFoundry APIへのHTTPS。構築Foundry PEの全IPを使い、業務通信として120番台に置く。 | `subnet:apim`, `ips:foundry` |
| 221 | `allow-key-vault-https-egress`<br>`N-APIM-OUT-03` | `subnet:apim` → `ips:apimKeyVault` | TCP／443 | [FLOW-APIM-KV](network-communication-requirements.md#flow-apim-kv) | APIM専用Key Vaultに置くNamed Valueの対象Secretを参照する。 | `subnet:apim`, `ips:apimKeyVault` |
| 223 | `allow-broker-https-egress`<br>`N-APIM-OUT-BROKER-HTTPS` | `subnet:apim` → `ip:broker` | TCP／443 | [FLOW-APIM-BROKER](network-communication-requirements.md#flow-apim-broker) | Broker専用の内部VIPへ直接接続する。 | `subnet:apim`, `ip:broker` |
| 320 | `allow-storage-egress`<br>`N-APIM-OUT-04` | `subnet:apim` → `regional-tag:Storage` | TCP／443 | [FLOW-APIM-STORAGE](network-communication-requirements.md#flow-apim-storage) | APIMが配置リージョンのStorage基盤へ接続する。 | `subnet:apim`、配置リージョン |
| 321 | `allow-sql-egress`<br>`N-APIM-OUT-05` | `subnet:apim` → `regional-tag:Sql` | TCP／1433 | [FLOW-APIM-SQL-PLATFORM](network-communication-requirements.md#flow-apim-sql-platform) | APIMが配置リージョンのSQL基盤へ接続する。 | `subnet:apim`、配置リージョン |
| 322 | `allow-key-vault-egress`<br>`N-APIM-OUT-06` | `subnet:apim` → `tag:AzureKeyVault` | TCP／443 | [FLOW-APIM-KV-PLATFORM](network-communication-requirements.md#flow-apim-kv-platform) | APIM製品のKey Vault基盤依存。AzureKeyVaultタグを使用し、構築PE指定の220番台規則とは別に記録する。 | `subnet:apim` |
| 323 | `allow-monitor-egress`<br>`N-APIM-OUT-07` | `subnet:apim` → `tag:AzureMonitor` | TCP／1886, 443 | [FLOW-APIM-MONITOR](network-communication-requirements.md#flow-apim-monitor) | APIMの監視・診断送信。AzureMonitorタグの公式依存ポートTCP1886と443を維持する。 | `subnet:apim` |
| 325 | `allow-entra-egress`<br>`N-APIM-OUT-09` | `subnet:apim` → `tag:AzureActiveDirectory` | TCP／443 | [FLOW-APIM-ENTRA](network-communication-requirements.md#flow-apim-entra) | Entraによるトークン／認証基盤のHTTPS。AzureActiveDirectoryタグは認証先到達を許可し、操作権限は認可で制限する。 | `subnet:apim` |
| 326 | `allow-credential-manager-egress`<br>`N-APIM-OUT-10` | `subnet:apim` → `tag:AzureConnectors` | TCP／443 | [FLOW-APIM-CREDENTIAL-MANAGER](network-communication-requirements.md#flow-apim-credential-manager) | APIM Credential ManagerのAzure Connectors依存。Brokerへのprivate API接続とは別のAzure基盤通信である。 | `subnet:apim` |
| 327 | `allow-internet-egress`<br>`N-APIM-OUT-11` | `subnet:apim` → `tag:Internet` | TCP／80, 443 | [FLOW-APIM-INTERNET](network-communication-requirements.md#flow-apim-internet) | 証明書検証などAPIMの外部HTTP／HTTPS依存。NSGではInternetを許可し、Firewall側で現在通る用途別FQDNを管理する。 | `subnet:apim` |
| 328 | `allow-time-sync-egress`<br>`N-APIM-OUT-12` | `subnet:apim` → `tag:Internet` | UDP／123 | [FLOW-APIM-NTP](network-communication-requirements.md#flow-apim-ntp) | APIM基盤の外部NTP。Internet宛UDP123を許可し、FirewallのFQDN回答差に依存しない許可と組み合わせる。 | `subnet:apim` |
| 329 | `allow-apim-ratelimits-counter-sync-egress`<br>`N-APIM-OUT-COUNTER` | `subnet:apim` → `subnet:apim` | UDP／4290 | [FLOW-APIM-COUNTER-SYNC](network-communication-requirements.md#flow-apim-counter-sync) | 受信counter-sync規則と対になるインスタンス間の新規送信。確立済み要求の応答専用規則ではない。 | `subnet:apim` |
| 330 | `allow-apim-internal-cache-egress`<br>`N-APIM-OUT-CACHE` | `subnet:apim` → `subnet:apim` | TCP／6381-6383 | [FLOW-APIM-INTERNAL-CACHE](network-communication-requirements.md#flow-apim-internal-cache) | 受信internal-cache規則と対になるインスタンス間の新規送信。サービス仕様上の通信として300番台へ置く。 | `subnet:apim` |
| 4096 | `deny-any-egress`<br>`N-APIM-OUT-TERMINAL` | Any → Any | Any／Any | `POLICY-APIM-OUT-DENY` | 列挙したAPIM新規送信以外を拒否する。許可通信の応答はNSGの接続状態で扱う。 | 固定literal／Azureタグのみ |

### Private Endpoint（`pep`）

#### Inbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 120 | `allow-apim-foundry-https-ingress`<br>`B-PE-05` | `subnet:apim` → `ips:foundry` | TCP／443 | [FLOW-APIM-FOUNDRY](network-communication-requirements.md#flow-apim-foundry) | APIMからFoundry PEへ到達する業務HTTPS。送信側規則と同じ構築PE全IPを宛先に使う。 | `subnet:apim`, `ips:foundry` |
| 221 | `allow-apim-key-vault-https-ingress`<br>`B-PE-02` | `subnet:apim` → `ips:apimKeyVault` | TCP／443 | [FLOW-APIM-KV](network-communication-requirements.md#flow-apim-kv) | APIMから専用Key Vault PEへの接続を許可する。 | `subnet:apim`, `ips:apimKeyVault` |
| 222 | `allow-portal-broker-key-vault-https-ingress`<br>`B-PE-03` | `subnet:portal`, `subnet:broker` → `ips:keyVault` | TCP／443 | [FLOW-ACA-KV](network-communication-requirements.md#flow-aca-kv) | Credential Broker等のACAワークロードから業務用Key Vault PEへのHTTPS。VNet直接経路の受信許可である。 | `subnet:portal`, `subnet:broker`, `ips:keyVault` |
| 223 | `allow-management-key-vault-https-ingress`<br>`B-PE-04` | `ip:management` → `ips:keyVault`, `ips:apimKeyVault` | TCP／443 | [FLOW-MGMT-KV](network-communication-requirements.md#flow-mgmt-kv) | 管理VMから業務用とAPIM専用のKey Vaultを保守する。担当者本人のデータ面の権限は別途付与する。 | `ip:management`, `ips:keyVault`, `ips:apimKeyVault` |
| 224 | `allow-management-foundry-https-ingress`<br>`B-PE-06` | `ip:management` → `ips:foundry` | TCP／443 | [FLOW-MGMT-FOUNDRY](network-communication-requirements.md#flow-mgmt-foundry) | 管理VMからFoundryを保守・確認するprivate HTTPS。APIM業務接続と実行主体を分ける。 | `ip:management`, `ips:foundry` |
| 225 | `allow-management-sql-1433-ingress`<br>`N-PE-IN-MGMT-SQL` | `ip:management` → `ips:sql` | TCP／1433 | [FLOW-MGMT-SQL](network-communication-requirements.md#flow-mgmt-sql) | 管理VMから構築したGateway／Portal DBを直接保守するSQL接続。保守者本人のEntra認証、対象DB内の権限、保守clientを使う。 | `ip:management`, `ips:sql` |
| 226 | `allow-portal-broker-sql-1433-ingress`<br>`B-PE-07` | `subnet:portal`, `subnet:broker` → `ips:sql` | TCP／1433 | [FLOW-ACA-SQL](network-communication-requirements.md#flow-aca-sql) | Broker／Portal／資材が作成するJobから共有SQL PEへの接続。SQL connection policyとDB認可を別に満たす。 | `subnet:portal`, `subnet:broker`, `ips:sql` |
| 227 | `allow-portal-broker-acr-https-ingress`<br>`B-PE-08` | `subnet:portal`, `subnet:broker` → `ips:registry` | TCP／443 | [FLOW-ACA-ACR](network-communication-requirements.md#flow-aca-acr) | ACAのimage取得に使うACR PEへのHTTPS。registryとdata endpointを含むPE NICの全IPを使う。 | `subnet:portal`, `subnet:broker`, `ips:registry` |
| 228 | `allow-build-acr-https-ingress`<br>`N-PEP-IN-BUILD-ACR` | `subnet:build` → `ips:registry` | TCP／443 | [FLOW-BUILD-ACR](network-communication-requirements.md#flow-build-acr) | ACR registry／dataの各PE IPへ限定する。 | `subnet:build`, `ips:registry` |
| 229 | `allow-management-audit-platform-blob-https-ingress`<br>`N-PEP-IN-MGMT-AUDIT-PLATFORM-BLOB-HTTPS` | `ip:management` → `ips:auditPlatformBlob` | TCP／443 | [FLOW-MGMT-AUDIT-PLATFORM](network-communication-requirements.md#flow-mgmt-audit-platform) | 管理VMから基盤監査Storage（`collectPlatform`）のBlob PE全IPへのHTTPS。 | `ip:management`, `ips:auditPlatformBlob` |
| 230 | `allow-management-audit-foundry-blob-https-ingress`<br>`N-PEP-IN-MGMT-AUDIT-FOUNDRY-BLOB-HTTPS` | `ip:management` → `ips:auditFoundryBlob` | TCP／443 | [FLOW-MGMT-AUDIT-FOUNDRY](network-communication-requirements.md#flow-mgmt-audit-foundry) | 管理VMからcollectFoundry監査コンテナーのBlob PEを読むHTTPS。Foundry API接続とは別の監査データ閲覧である。 | `ip:management`, `ips:auditFoundryBlob` |
| 246 | `allow-management-maintenance-blob-https-ingress`<br>`N-PEP-IN-MGMT-MAINTENANCE-BLOB-HTTPS` | `ip:management` → `ips:maintenanceBlob` | TCP／443 | [FLOW-MGMT-MAINTENANCE](network-communication-requirements.md#flow-mgmt-maintenance) | 維持管理資料専用StorageのBlob PE全IPへのHTTPSを管理VMに限定する。 | `ip:management`, `ips:maintenanceBlob` |
| 4096 | `deny-any-ingress`<br>`B-PE-14` | Any → Any | Any／Any | `POLICY-PEP-IN-DENY` | 列挙したclient→PE接続以外を拒否する。PEサブネットのNSGポリシー有効化と組み合わせる。 | 固定literal／Azureタグのみ |

#### Outbound

カスタム規則は作成しない。Azure既定Outboundと許可接続のstateful応答を維持する。サービス側からの新規接続を仮定したPE用Allowは作成しない。

### 管理VM（`management`）

#### Inbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 210 | `allow-rdp-ingress`<br>`N-MGMT-IN-RDP` | `cidrs:rdpSources` → `ip:management` | TCP／3389 | [FLOW-MGMT-RDP](network-communication-requirements.md#flow-mgmt-rdp) | 配備するBastionのサブネット、または承認済み既存踏み台からのRDPを許可する。 | VMのプライベートIPと承認済み接続元 |
| 4096 | `deny-any-ingress`<br>`B-MGMT-19` | Any → Any | Any／Any | `POLICY-MGMT-IN-DENY` | 承認済みRDP規則に一致しない新規受信を拒否する。 | 固定literalのみ |

#### Outbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 220 | `allow-key-vault-https-egress`<br>`B-MGMT-02` | `ip:management` → `ips:keyVault`, `ips:apimKeyVault` | TCP／443 | [FLOW-MGMT-KV](network-communication-requirements.md#flow-mgmt-kv) | 管理VMから業務用とAPIM専用のVaultを保守する。 | `ip:management`, `ips:keyVault`, `ips:apimKeyVault` |
| 223 | `allow-foundry-https-egress`<br>`B-MGMT-21` | `ip:management` → `ips:foundry` | TCP／443 | [FLOW-MGMT-FOUNDRY](network-communication-requirements.md#flow-mgmt-foundry) | Foundryのprivate API保守。管理VMを全資源の保守拠点とするためAPIM以外の実行主体を許可する。 | `ip:management`, `ips:foundry` |
| 224 | `allow-sql-1433-egress`<br>`N-MGMT-OUT-SQL` | `ip:management` → `ips:sql` | TCP／1433 | [FLOW-MGMT-SQL](network-communication-requirements.md#flow-mgmt-sql) | 保守者が管理VMからGateway／Portalの構築DBへ到達する経路。DB側で保守者本人の権限を確認する。 | `ip:management`, `ips:sql` |
| 227 | `allow-audit-platform-blob-https-egress`<br>`N-MGMT-OUT-AUDIT-PLATFORM-BLOB-HTTPS` | `ip:management` → `ips:auditPlatformBlob` | TCP／443 | [FLOW-MGMT-AUDIT-PLATFORM](network-communication-requirements.md#flow-mgmt-audit-platform) | 基盤監査Storage（`collectPlatform`）のBlobを、対象コンテナーの読取権限を付与された保守者本人が閲覧する。 | `ip:management`, `ips:auditPlatformBlob` |
| 228 | `allow-audit-foundry-blob-https-egress`<br>`N-MGMT-OUT-AUDIT-FOUNDRY-BLOB-HTTPS` | `ip:management` → `ips:auditFoundryBlob` | TCP／443 | [FLOW-MGMT-AUDIT-FOUNDRY](network-communication-requirements.md#flow-mgmt-audit-foundry) | collectFoundry監査Blobのprivate閲覧。Foundry API通信と分け、構築Blob PE全IPへ許可する。 | `ip:management`, `ips:auditFoundryBlob` |
| 229 | `allow-maintenance-blob-https-egress`<br>`N-MGMT-OUT-MAINTENANCE-BLOB-HTTPS` | `ip:management` → `ips:maintenanceBlob` | TCP／443 | [FLOW-MGMT-MAINTENANCE](network-communication-requirements.md#flow-mgmt-maintenance) | 維持管理資料の取得・更新用に管理VMから専用Blob PEへHTTPSを許可する。 | `ip:management`, `ips:maintenanceBlob` |
| 320 | `allow-azure-resource-manager-egress`<br>`B-MGMT-06` | `subnet:management` → `tag:AzureResourceManager` | TCP／443 | [FLOW-MGMT-ARM](network-communication-requirements.md#flow-mgmt-arm) | 資源情報取得・更新、保守token／diagnostics取得等のARM操作。到達許可と操作ごとのRBACを分ける。 | `subnet:management` |
| 321 | `allow-entra-egress`<br>`B-MGMT-07` | `subnet:management` → `tag:AzureActiveDirectory` | TCP／443 | [FLOW-MGMT-ENTRA](network-communication-requirements.md#flow-mgmt-entra) | Entra認証基盤のHTTPS。VMのローカルIMDS取得とは異なる上流サービスへの接続である。 | `subnet:management` |
| 322 | `allow-monitor-egress`<br>`B-MGMT-08` | `subnet:management` → `tag:AzureMonitor` | TCP／443 | [FLOW-MGMT-MONITOR](network-communication-requirements.md#flow-mgmt-monitor) | AMAの監視送信と保存ログ閲覧等のMonitor接続。構築Workspace閲覧認可は別途設定する。 | `subnet:management` |
| 323 | `allow-kms-egress`<br>`N-MGMT-OUT-KMS` | `subnet:management` → `tag:AzureCloud` | TCP／1688 | [FLOW-MGMT-WINDOWS-ACTIVATION](network-communication-requirements.md#flow-mgmt-windows-activation) | FirewallでAzure WindowsのKMSに限定する。 | `subnet:management` |
| 324 | `allow-internet-egress`<br>`B-MGMT-10` | `subnet:management` → `tag:Internet` | TCP／80, 443 | [FLOW-MGMT-INTERNET](network-communication-requirements.md#flow-mgmt-internet) | client準備、証明書、承認済み宛先、ACA Dev API等の外部HTTP／HTTPS。Firewallで用途別FQDNを制限するためのNSG到達許可である。 | `subnet:management` |
| 4096 | `deny-any-egress`<br>`B-MGMT-20` | Any → Any | Any／Any | `POLICY-MGMT-OUT-DENY` | 列挙した管理VM新規送信以外を拒否する。Azure提供DNS・IMDS等の基盤例外はこのAny拒否だけでは遮断されない。 | 固定literal／Azureタグのみ |

### Portal用ACA（`portal`）

Portal用の内部環境のサブネットに、次の規則を適用する。

#### Inbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 120 | `allow-firewall-https-ingress`<br>`B-ACA-03` | `subnet:firewall` → `subnet:portal` | TCP／443, 31443 | [FLOW-APPGW-ACA](network-communication-requirements.md#flow-appgw-aca) | FirewallからPortalのHTTPS ingressと基盤node portへ到達する。 | `subnet:firewall`, `subnet:portal` |
| 320 | `allow-azure-load-balancer-ingress`<br>`B-ACA-05` | `tag:AzureLoadBalancer` → `subnet:portal` | TCP／30000-32767 | [FLOW-ACA-LOAD-BALANCER](network-communication-requirements.md#flow-aca-load-balancer) | ACA基盤のLoad Balancer probe。ACAの公開仕様に沿ってTCP node port範囲を許可する。 | `subnet:portal` |
| 321 | `allow-aca-internal-ingress`<br>`B-ACA-INTERNAL-IN` | `subnet:portal` → `subnet:portal` | Any／Any | [FLOW-ACA-INTERNAL](network-communication-requirements.md#flow-aca-internal) | managed基盤の同一サブネット内通信を許可する。 | `subnet:portal` |
| 4096 | `deny-any-ingress`<br>`N-ACA-IN-TERMINAL` | Any → Any | Any／Any | `POLICY-ACA-IN-DENY` | 明示許可以外の新規受信を拒否する。 | 固定literalのみ |

#### Outbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 120 | `allow-agw-https-egress`<br>`B-ACA-11` | `subnet:portal` → `ip:appGatewayPublic` | TCP／443 | [FLOW-ACA-APPGW](network-communication-requirements.md#flow-aca-appgw) | Portal等のACAワークロードから公開AppGW経由でAPI入口へ到達するHTTPS。構築AppGW公開IPだけを指定する。 | `subnet:portal`, `ip:appGatewayPublic` |
| 220 | `allow-key-vault-https-egress`<br>`B-ACA-06` | `subnet:portal` → `ips:keyVault` | TCP／443 | [FLOW-ACA-KV](network-communication-requirements.md#flow-aca-kv) | Portal用環境のアプリが業務用Key Vault PEへ接続するHTTPS。private DNS、経路、認可と組み合わせる。 | `subnet:portal`, `ips:keyVault` |
| 221 | `allow-sql-1433-egress`<br>`B-ACA-07` | `subnet:portal` → `ips:sql` | TCP／1433 | [FLOW-ACA-SQL](network-communication-requirements.md#flow-aca-sql) | Portal用環境のAppとJobから共有SQL PEへ接続するTCP1433。現在のVNet直接経路を記録する。 | `subnet:portal`, `ips:sql` |
| 222 | `allow-acr-https-egress`<br>`B-ACA-08` | `subnet:portal` → `ips:registry` | TCP／443 | [FLOW-ACA-ACR](network-communication-requirements.md#flow-aca-acr) | 構築ACRからimageを取得するHTTPS。PE NICのregistry／data用全IPを許可する。 | `subnet:portal`, `ips:registry` |
| 320 | `allow-aca-internal-egress`<br>`B-ACA-02` | `subnet:portal` → `subnet:portal` | Any／Any | [FLOW-ACA-INTERNAL](network-communication-requirements.md#flow-aca-internal) | ACAサブネット内の基盤通信。内部portの完全な固定契約を推測せず、同サブネット宛Anyを明示する。 | `subnet:portal` |
| 321 | `allow-entra-egress`<br>`B-ACA-12` | `subnet:portal` → `tag:AzureActiveDirectory` | TCP／443 | [FLOW-ACA-ENTRA](network-communication-requirements.md#flow-aca-entra) | Entraへの上流HTTPS依存。ACAが供給するローカルIDENTITY_ENDPOINTの取得処理とは分ける。 | `subnet:portal` |
| 322 | `allow-monitor-egress`<br>`B-ACA-14` | `subnet:portal` → `tag:AzureMonitor` | TCP／443 | [FLOW-ACA-MONITOR](network-communication-requirements.md#flow-aca-monitor) | ACAのログ／監視基盤へのHTTPS送信。NSG Allowだけでログ本文の収集成功とは判定しない。 | `subnet:portal` |
| 323 | `allow-mcr-egress`<br>`B-ACA-15` | `subnet:portal` → `tag:MicrosoftContainerRegistry` | TCP／443 | [FLOW-ACA-MCR](network-communication-requirements.md#flow-aca-mcr) | Microsoft Container Registryの基盤image／artifact取得。構築ACR PEからの取得とは別通信である。 | `subnet:portal` |
| 324 | `allow-afd-first-party-egress`<br>`B-ACA-16` | `subnet:portal` → `tag:AzureFrontDoor.FirstParty` | TCP／443 | [FLOW-ACA-PLATFORM-PACKAGES](network-communication-requirements.md#flow-aca-platform-packages) | Azure Front Door FirstParty経由の基盤配布・パッケージ依存。MCR等の配布依存とあわせて仕様を参照する。 | `subnet:portal` |
| 325 | `allow-firewall-routed-public-https-egress`<br>`B-ACA-21` | `subnet:portal` → `tag:Internet` | TCP／443 | [FLOW-ACA-PLATFORM-PACKAGES](network-communication-requirements.md#flow-aca-platform-packages) | CDNを含む公開HTTPSを固定UDRでFirewallへ転送し、許可済みの宛先に絞る。 | `subnet:portal`、構築Firewallへ向かう固定UDR |
| 4096 | `deny-any-egress`<br>`N-ACA-OUT-TERMINAL` | Any → Any | Any／Any | `POLICY-ACA-OUT-DENY` | 明示した送信許可以外の新規接続を拒否する。 | 固定literal／Azureタグのみ |

### Broker専用ACA（`broker`）

Brokerの業務入口をAPIMのサブネットに限定する。専用環境の基盤通信と必要な送信を許可し、受信・送信とも末尾で拒否する。

#### Inbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 220 | `allow-apim-https-ingress`<br>`N-BROKER-APIM-HTTPS-INGRESS` | `subnet:apim` → `subnet:broker` | TCP／443, 31443 | [FLOW-APIM-BROKER](network-communication-requirements.md#flow-apim-broker) | APIMのBroker HTTPS入口。443とACAのnode portを許可。 | `subnet:apim`, `subnet:broker` |
| 320 | `allow-azure-load-balancer-ingress`<br>`N-BROKER-AZURE-LOAD-BALANCER-INGRESS` | `tag:AzureLoadBalancer` → `subnet:broker` | TCP／30000-32767 | [FLOW-ACA-LOAD-BALANCER](network-communication-requirements.md#flow-aca-load-balancer) | Broker環境のロードバランサーprobe。 | `subnet:broker` |
| 321 | `allow-broker-internal-ingress`<br>`N-BROKER-ACA-INTERNAL-INGRESS` | `subnet:broker` → `subnet:broker` | Any／Any | [FLOW-ACA-INTERNAL](network-communication-requirements.md#flow-aca-internal) | 専用サブネット内に限って基盤内通信を許可。 | `subnet:broker` |
| 4096 | `deny-any-ingress`<br>`N-BROKER-DENY-ANY-INGRESS` | Any → Any | Any／Any | `POLICY-BROKER-IN-DENY` | Portal用ACA、AppGW、管理VMを含む未許可の受信を拒否。 | 固定literalのみ |

#### Outbound

| 優先度 | 規則名／設計ID | 送信元 → 宛先 | プロトコル／宛先ポート | 通信・判断ID | 用途・採用理由 | 構築情報への依存 |
| --- | --- | --- | --- | --- | --- | --- |
| 220 | `allow-key-vault-https-egress`<br>`N-BROKER-KEY-VAULT-HTTPS-EGRESS` | `subnet:broker` → `ips:keyVault` | TCP／443 | [FLOW-ACA-KV](network-communication-requirements.md#flow-aca-kv) | 業務用Vaultの専用secret参照。 | `subnet:broker`, `ips:keyVault` |
| 221 | `allow-sql-1433-egress`<br>`N-BROKER-SQL-1433-EGRESS` | `subnet:broker` → `ips:sql` | TCP／1433 | [FLOW-ACA-SQL](network-communication-requirements.md#flow-aca-sql) | credentials DBと初期化・定期照合Jobの接続。 | `subnet:broker`, `ips:sql` |
| 222 | `allow-acr-https-egress`<br>`N-BROKER-ACR-HTTPS-EGRESS` | `subnet:broker` → `ips:registry` | TCP／443 | [FLOW-ACA-ACR](network-communication-requirements.md#flow-aca-acr) | ACA App／JobのACRイメージ取得。 | `subnet:broker`, `ips:registry` |
| 223 | `allow-arm-https-egress`<br>`N-BROKER-ARM-HTTPS-EGRESS` | `subnet:broker` → `tag:AzureResourceManager` | TCP／443 | [FLOW-ACA-ARM](network-communication-requirements.md#flow-aca-arm) | CMとBrokerの照合で使うARM API。 | `subnet:broker` |
| 320 | `allow-broker-internal-egress`<br>`N-BROKER-ACA-INTERNAL-EGRESS` | `subnet:broker` → `subnet:broker` | Any／Any | [FLOW-ACA-INTERNAL](network-communication-requirements.md#flow-aca-internal) | 専用サブネット内に限って基盤内通信を許可。 | `subnet:broker` |
| 321 | `allow-entra-egress`<br>`N-BROKER-ENTRA-EGRESS` | `subnet:broker` → `tag:AzureActiveDirectory` | TCP／443 | [FLOW-ACA-ENTRA](network-communication-requirements.md#flow-aca-entra) | 認証・公開鍵取得・OBO交換。 | `subnet:broker` |
| 322 | `allow-monitor-egress`<br>`N-BROKER-MONITOR-EGRESS` | `subnet:broker` → `tag:AzureMonitor` | TCP／443 | [FLOW-ACA-MONITOR](network-communication-requirements.md#flow-aca-monitor) | Broker環境の監視・診断。 | `subnet:broker` |
| 323 | `allow-mcr-egress`<br>`N-BROKER-MCR-EGRESS` | `subnet:broker` → `tag:MicrosoftContainerRegistry` | TCP／443 | [FLOW-ACA-MCR](network-communication-requirements.md#flow-aca-mcr) | ACA基盤のMCR依存。 | `subnet:broker` |
| 324 | `allow-afd-first-party-egress`<br>`N-BROKER-AFD-FIRST-PARTY-EGRESS` | `subnet:broker` → `tag:AzureFrontDoor.FirstParty` | TCP／443 | [FLOW-ACA-PLATFORM-PACKAGES](network-communication-requirements.md#flow-aca-platform-packages) | ACA基盤配布に使うサービス依存。 | `subnet:broker` |
| 4096 | `deny-any-egress`<br>`N-BROKER-DENY-ANY-EGRESS` | Any → Any | Any／Any | `POLICY-BROKER-OUT-DENY` | Portal用ACAと公開AppGWを含む未許可の送信を拒否。 | 固定literalのみ |

### PII専用中継のACA（`pii`）

対象のRESTとResponses WebSocketには同じ専用中継を使う。各経路の両端に[PII用NSGの規則](../../../infra/modules/network/nsg/pii-rules.json)を適用する。表の番号は送信側と受信側の優先度を示す。 [通信要件](network-communication-requirements.md) · [規則名と運用上の確認](../../operations/network-security-groups.md#pii-relay)

| 通信 | 送信元 → 宛先 | 送信／受信 | 用途 |
| --- | --- | --- | --- |
| `FLOW-APIM-PII` | `subnet:apim` → `ip:pii` | 242／120 | APIMは内部VIPのTCP 443に接続する。ACA側はAPIMからの443とノードポート31443を受け付ける。 |
| `FLOW-PII-FOUNDRY` | `subnet:pii` → `ips:piiLanguage`、`ips:piiCreative` | 120／242 | Languageの検査とモデル呼び出し。 |
| `FLOW-PII-RECEIPTS` | `subnet:pii` → `ips:piiReceipts` | 121／243 | Cosmos DBの検査記録の照合と更新。 |
| `FLOW-PII-PLATFORM` | `subnet:pii` → `ips:keyVault`、`ips:apimKeyVault` | 122／244 | 両Vaultの専用シークレットの参照。 |
| `FLOW-PII-PLATFORM` | `subnet:pii` → `ips:registry` | 123／245 | 専用の取得用IDによるACRイメージ取得。 |

### 監査中継と索引Jobの専用ACA（`relay`、`index`）

中継側はFirewallからのHTTPSを受け、APIM内部VIP、専用Event HubsのPE、ACRのPEへ送信する。Event HubsにはAMQP over WebSocketsのTCP 443を使う。索引Job側はプラットフォーム監査BlobとACRのPEへ送信する。APIMの業務入口は中継のサブネットから受け付ける。両環境とも専用のNSG・UDRを持ち、環境内とロードバランサーの基盤通信を許可し、新規通信の残りを両方向で拒否する。PE側も用途に応じた送信元サブネットを許可する。 [監査用NSGと対向規則の正本](../../../infra/modules/network/nsg/audit-rules.json) · [ACAの委任サブネット要件](https://learn.microsoft.com/en-us/azure/container-apps/custom-virtual-networks#subnet)

### 一時Linuxワーカー（`build`）

専用サブネットにパブリックIPを持たない一時VMを作る。受信は優先度4096で拒否する。送信はACRと証明書結果BlobのPrivate EndpointへのTCP 443、Internet宛のTCP 80／443を明示してから優先度4096で拒否する。デフォルトUDRでFirewallへ送り、ビルド用の配布先に限定する。ルートのBGP伝搬とサブネットの既定送信アクセスは無効にする。 [ビルド用NSG定義](../../../infra/modules/network/nsg/build-rules.json) · [Firewall Policy設計](firewall-policy-design.md#rcg-egress--allow-build-egress)

## 既定規則と拒否範囲

Azureは各NSGへ次の6既定規則を持たせる。資材で再作成・変更しない。カスタム規則が先に一致すれば既定規則には到達しない。

| 方向 | 優先度／既定名称 | 送信元 → 宛先 | プロトコル／ポート | 判断ID／意味 |
| --- | --- | --- | --- | --- |
| Inbound | 65000 `AllowVNetInBound` | VirtualNetwork → VirtualNetwork | Any／Any | `POLICY-DEFAULT-VNET-IN`。到達可能なVNet範囲を既定許可する。 |
| Inbound | 65001 `AllowAzureLoadBalancerInBound` | AzureLoadBalancer → Any | Any／Any | `POLICY-DEFAULT-LB-IN`。Azure LBの既定受信許可。 |
| Inbound | 65500 `DenyAllInBound` | Any → Any | Any／Any | `POLICY-DEFAULT-DENY-IN`。ここまで許可されない新規受信を拒否。 |
| Outbound | 65000 `AllowVnetOutBound` | VirtualNetwork → VirtualNetwork | Any／Any | `POLICY-DEFAULT-VNET-OUT`。到達可能なVNet範囲を既定許可する。 |
| Outbound | 65001 `AllowInternetOutBound` | Any → Internet | Any／Any | `POLICY-DEFAULT-INTERNET-OUT`。Internet向け既定送信許可。 |
| Outbound | 65500 `DenyAllOutBound` | Any → Any | Any／Any | `POLICY-DEFAULT-DENY-OUT`。ここまで許可されない新規送信を拒否。 |

`VirtualNetwork`は単に「このVNetに作った資源だけ」を示すタグではない。peering、接続ネットワーク、経路設定によって範囲が変わるため、ハブ＆スポーク移行時は既定規則の実効範囲も再確認する。

| NSG | Inboundの実効方針 | Outboundの実効方針 | 採用理由・判断 |
| --- | --- | --- | --- |
| AppGW | 明示Allowの後、4096で拒否 | 3件の明示Allowと既定許可を維持。カスタム末尾Denyなし | 標準v2のInternet向け包括送信許可という公式制約を維持する。Network Isolationの例外をSKU名だけで適用しない。明示Allowだけで送信先が3宛先へ限定されるとは解釈しない。 |
| APIM | 明示Allowの後、4096で拒否 | 明示Allowの後、4096で拒否 | 通常入口・保守・製品基盤依存・内部同期を列挙し、その外の新規接続を拒否する。 |
| PE | 明示Allowの後、4096で拒否 | カスタム規則なし、既定を維持 | `privateEndpointNetworkPolicies: NetworkSecurityGroupEnabled`でclient接続を評価する。PE応答のための新規送信Allowは作成しない。 |
| 管理VM | 承認済み踏み台から対象VMの `/32` 宛RDPを許可し、4096で拒否 | 明示Allowの後、4096で拒否 | EntraのVMログイン権限を作業時間中に付与する。 |
| 一時Linuxワーカー | 4096で全受信を拒否 | 明示Allowの後、4096で拒否 | ACR・証明書結果のPEとビルド依存先へ送信する。公開宛先は専用UDRでFirewallへ送る。 |
| Portal用・Broker用ACA | 明示Allowの後、4096で拒否 | 明示Allowの後、4096で拒否 | 各ACAの同一サブネット、Azure Load Balancer、製品依存、ACR／SQL／Key Vault PE、業務通信を明示する。Azure提供DNSのプラットフォーム例外は維持する。 |

NSGはstatefulである。許可された接続への応答専用Allowを追加しない。一方、APIMのcounter-sync／cacheなど対向からも新規接続する製品通信は両方向で定義する。NSG規則の変更が既存接続へ直ちに再評価されるとは限らないため、拒否の確認は新規接続で行う。

Azure提供DNS、VM IMDS、DHCP、Agent host channel、ホスト時刻提供、loopback、managed service内部処理を通常のAny末尾Denyで完全遮断できるとは説明しない。[NSGにしない基盤通信](platform-communications.md)が、ポート・専用タグ・guest条件と例外を記録する。Azure提供DNS53への例外をカスタムDNS宛53全般へ一般化しない。

## 判断記録

| 判断 | 採用した設計 | 理由・確認条件 |
| --- | --- | --- |
| `DEC-NSG-FIXED-SET` | catalog v6の固定規則 | 通信要件に対応する規則の作成条件を固定し、構築CIDR・割当IPを差し込む。 |
| `DEC-NSG-PRIORITIES` | 120／220／320から1ずつ、終端4096 | 業務要求、基盤固有、Azure仕様を区別し、帯の先頭を将来の追加用に空ける。 |
| `DEC-NSG-APPGW-HTTPS` | AppGWからAPIM／PortalへHTTPS443 | FirewallのTLS検査後の送信元をNSGで許可し、AppGWから各内部VIPへの経路はFirewallを通す。 |
| `DEC-NSG-STANDARD-DNS` | VNet／Firewall上流をAzure提供DNSに固定 | 通常のcustom DNS TCP／UDP53規則や作成スイッチを初期集合へ追加しない。 |
| `DEC-NSG-NTP` | APIMのInternet宛UDP123とNSG328を維持 | VNet標準DNSとFirewallの独立したFQDN回答差でAPIM NTPを遮断しない。APIM時刻確認は通信許可と分けて実証する。 |
| `DEC-NSG-MGMT-HOST-TIME` | WindowsはAzureホストの時刻を使用 | `VMICTimeProvider`とWindows Time Serviceで同期し、時刻同期元はゲストで確認する。 |
| `DEC-NSG-LB-ANY` | AppGWのLB受信は送信元以外Any | AppGWの基盤プローブの送信元をAzureLoadBalancerタグで明示する。 |
| `DEC-NSG-APIM-LB-PROBE` | APIMのLB受信はTCP 6390、6391 | 基盤の正常性プローブ用のTCP 6390と、任意の個別マシン監視に備えてTCP 6391を許可する。 [Classic APIMの必要なポート](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference#required-ports) |
| `DEC-NSG-TERMINAL-DENY` | 全NSGの受信とAPIM／管理VM／一時Linuxワーカー／ACAの送信に終端拒否 | 製品依存と接続経路を明示したうえで既定Allowより先に拒否する。 |
| `DEC-SQL-PROXY` | 共有SQLはProxy、SQL向け送受信4規則はTCP1433 | 宛先を構築SQL PEへ限定し、Portalの接続・認証処理で利用する。 [Proxyの採用理由](sql-connectivity.md)を参照。 |
| `DEC-NSG-AUDIT-BLOB-PE` | 監査Storage2組へBlob PEと管理VM送受信4規則を常設 | 監査Blobのprivate閲覧を用意し、対象コンテナーのData Reader権限を作業期間中だけ担当者本人へ付与する。 |
| `DEC-NSG-NO-FIREWALL-SUBNET` | AzureFirewallSubnetへ顧客NSGを関連付けない | Azure Firewallの公式制約を守り、顧客通信はFirewall Policyで管理する。 |

初期の規則集合は資材に定義する。構築時にアドレスを差し込み、Brokerは業務で使う接続プロファイルの数にかかわらず構築する。

## 資材と初回構築

| 正本・実装 | 役割 |
| --- | --- |
| [NSG JSON正本](../../../infra/modules/network/nsg/core-rules.json) | catalog v6の規則tupleと設計ID。固定規則の照合基準。 |
| [network.bicep](../../../infra/modules/network/network.bicep) | 基本構成のNSG、サブネット関連付け、静的基盤規則、標準DNS。 |
| [network-bindings.bicep](../../../infra/modules/network/network-bindings.bicep) | 割当IP・PE全IPを使う動的規則、監査Blobの4規則、終端Deny。 |
| [portal-network.bicep](../../../infra/modules/network/portal-network.bicep)／[bindings](../../../infra/modules/network/portal-network-bindings.bicep) | ACR PE全IP、ACA VIP、ACAの終端拒否、AppGW→バックエンドのTLS検査規則。 |
| [credential-broker-network.bicep](../../../infra/modules/network/credential-broker-network.bicep) | 共有SQL PE全IP、APIM→ACAと管理VM→SQL。 |
| [pii-network.bicep](../../../infra/modules/network/pii-network.bicep) | APIMからPII専用中継の内部VIPへの許可と、PII専用中継から各PEへの許可 |
| [fixed_nsg.py](../../../scripts/deployment/helpers/fixed_nsg.py) | 配備前に作成済みの規則を照合し、配備後に全規則と関連付けを検証。 |

構築再開時は作成済みの現行規則と必要なアドレスだけを照合する。未知の規則や通信条件のずれを検知すると基盤のネットワーク配備に進む前に停止する。

## 受入確認

資材から展開した規則の名前・方向・優先度・Allow/Deny・プロトコル・ポート・アドレスと、実際のサブネットへの関連付けを照合する。許可元、拒否、DNS、PE到達、HTTPS、認可は実構築後の新規接続で確認する。合成試験と受入条件は [ネットワークの検証](../../testing/network-security-validation.md) を参照する。

## 公式仕様と調査の位置づけ

| 仕様 | 参照・採用への影響 |
| --- | --- |
| NSG評価・stateful・既定規則 | [NSG overview](https://learn.microsoft.com/en-us/azure/virtual-network/network-security-groups-overview)。優先度、応答、新規接続、既定範囲を区別する。 |
| サービスタグ | [Service tags overview](https://learn.microsoft.com/en-us/azure/virtual-network/service-tags-overview)。タグへの到達と認可を区別する。 |
| AppGW v2 NSG／Network Isolation | [Infrastructure configuration](https://learn.microsoft.com/en-us/azure/application-gateway/configuration-infrastructure#network-security-groups)、[Private deployment](https://learn.microsoft.com/en-us/azure/application-gateway/application-gateway-private-deployment)。標準v2の制約とIsolation例外を混同しない。 |
| APIM VNet基盤依存 | [Virtual network reference](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference)。管理3443、counter4290、cache6381–6383、Azure依存、NTP123を明示する。 |
| Azure Windowsの時刻同期 | [Azure Windows VMの時刻同期](https://learn.microsoft.com/en-us/azure/virtual-machines/windows/time-sync)。Windows管理VMはホスト時刻を使用する。 |
| ACA NSG／送信 | [Firewall integration](https://learn.microsoft.com/en-us/azure/container-apps/firewall-integration#nsg-allow-rules)、[Use Azure Firewall](https://learn.microsoft.com/en-us/azure/container-apps/use-azure-firewall)。内部node portとmanaged基盤依存を保持する。 |
| Azure提供DNS等の共通IP | [Azure共通IPの仕様](https://learn.microsoft.com/en-us/azure/virtual-network/what-is-ip-address-168-63-129-16)。通常NSG／UDR例外を他DNSや全通信へ一般化しない。 |
| PEのNSG評価 | [Network policies](https://learn.microsoft.com/en-us/azure/private-link/disable-private-endpoint-network-policy)。PE subnetworkへのNSG評価を明示的に有効化する。 |
| Firewallサブネット | [Firewall FAQ](https://learn.microsoft.com/en-us/azure/firewall/firewall-faq)。AzureFirewallSubnetへ顧客NSGを関連付けない。 |

公式ソースコードは提供機構やclientの接続先解決を確認する補助、Issueは条件付きの再現例として使う。公開masterの実装を実配備版の証拠にしたり、Issueを完全な必要宛先の公式契約に置き換えたりしない。詳細な基盤例外とソース参照は[platform-communications.md](platform-communications.md)を参照する。
