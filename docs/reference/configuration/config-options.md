# 標準configのリファレンス

Portal認証とGateway OBOは基盤で作成した用途別マネージドIDのフェデレーション資格情報を使います。PortalアプリのClient IDは初期構築後に登録してから入力します。 [構築順序](../../setup/11-entra-portal.md) · [フェデレーションの運用](../../operations/portal-authentication.md)

[初回構築の手順](../../../README.md#新規クローンから構築する) · [環境別params](../../setup/04-params.md)


3環境の標準configは初回構築でそのまま使います。このページは既定値と、SKU・モデル・保護機能を見直す場合の参照資料です。環境固有のID・IP・公開名はparamsで管理します。

環境・サービス別の容量と受入条件は[prod・stg・devの容量設計](environment-capacity.md)を参照してください。

## 3環境の標準構成

| 正本 | 主な初期構成 | 選ぶときの確認 |
| --- | --- | --- |
| `infra/config/prod.json` | 本番用SKU・ゾーン、約7年の監査保持 | SKU・ゾーンと保護の受入条件 |
| `infra/config/stg.json` | 本番と同じ公開入口と認証方式 | ステージングの機能受入条件 |
| `infra/config/dev.json` | APIM Developer、短い監査保持 | 機能確認と撤去の条件 |

[第04章](../../setup/04-params.md)で、profileに対応する正本の相対パスをparamsの`configFile`で確認します。SKU・ゾーン・Foundryのモデル定義などは、選択したprofileに合わせて[サービス別JSON](../../../infra/config/capacity/)から合成します。App Gateway・APIM・Broker・Broker SQLの数量は、標準値を記入済みの公開例をもとに、保護paramsの `capacity` で指定します。 [容量の入力項目](parameters.md#環境ごとに確定する容量)

## 標準設定を調整する場合

1. FirewallのSKU・IDPS、AppGW／APIM／VM等のSKUとゾーンを確認する。Firewallの全環境はPremiumで、IDPSはDeny（Alert and Deny）から開始する。
2. Foundryの配備候補と、各API定義で公開計画・Portal掲載に使うモデル名を照合する。配備する版・SKU・容量を確認する。 [Foundryのモデル設定](../../../apps/foundry/models.json) · [Foundryの個別配備](../../tips/foundry-model-deployment.md#計画と配備)
3. 音声等の利用機能、WAF上限、回数制限、監査保持、削除保護、証明書更新の動作を確認する。通常HTTP／HTTPSの入口保護と、初期NSGの固定集合を確認する。
4. 同じparamsでローカル検査し、整合を確認する。

```sh
python3 -B scripts/deployment/helpers/configuration.py validate --config "$DEPLOY_PARAMS_FILE"
```

公開configの`services.modelDeployments`は初期セットです。すべての導入先に、そのモデルの提供地域・利用枠・購入資格があるとは限りません。モデルのカタログ、退役日、SKU、必要TPM／RPMと料金を確認します。capacityの単位・換算はモデルとSKUごとに異なります。APIを公開するときは、削除したモデルを許可一覧に残さず、配備名・公開操作と同時に揃えます。

Claudeは手動公開するため、初回構築のモデル配備一覧に含めません。

## 公開証明書の設定

証明書はAzure Public DNSのDNS-01認証で自動発行・更新します。`certificate.mode`は`dnsPlugin`、プラグインは資材固定の`Azure`を使用します。Gateway／Portalの公開名から証明書のSANを生成し、対応するCNAMEの宛先へ検証専用ゾーンのTXTを作ります。必要な入力とUAMIの権限は [環境別params](../../setup/04-params.md) · [公開DNSの準備](../../setup/02-public-dns.md) を参照してください。

## configリファレンス

スキーマは [標準config](../../../infra/config/options.schema.json)／[合成設定](../../../infra/config/configuration.schema.json)。下表は資材の初期値と動作で、導入先のtenant・domain・IPを指定する欄ではありません。


### 標準値を変える場合だけ確認する項目（config）

以下はconfig側のSKU・ゾーン・ポート・モデル配備・通信と保護機能の標準設定です。リージョン・タグ・このVNet内のIP計画・アプリ登録・VMログイン主体は前節のparamsへ記載します。標準APIはAPI正本を常用し、追加Foundry権限と監査readerは初期空に固定します。VNetとFirewallのDNSはBicep内でAzure提供DNSに固定し、JSONの入力項目にはしません。NSG／Firewallの初期規則、APIMの外部NTP許可と管理VMのAzureホスト時刻同期も資材内で固定します。API・権限の要素形式は[paramsの記述形式](../gateway/api-definitions.md#api権限の記述形式)で説明します。`environmentName`は命名用です。test/dev/prodという文字列でSKU・保持・保護を切り替えません。

`[]`は空配列、`{}`は空オブジェクトです。両ファイルの`$schema`はエディター補助、`$comment`は説明で、Azureへ送信しません。

4つの初期プロジェクトの実リソース名は `proj-<環境>-<製品>-<用途>` です。既定の表示名は `egakumi (language)` のように用途を添えます。 [Microsoftのプロジェクト定義](https://learn.microsoft.com/en-us/azure/templates/microsoft.cognitiveservices/2025-06-01/accounts/projects)

#### 環境の標準ファイル

初回構築ではプロファイルのファイル名をそのまま使います。各パスの解決先は `.local/<environment>/` です。Firewall の CA は [第05章の azd up](../../setup/05-build-infra.md) で発行します。

| configの項目 | 同じ環境での保存先 |
| --- | --- |

#### ネットワークの通信機能（network）

真偽値は肯定形で命名します。`network.bgpRoutePropagation`配下の各値はtrueで経路を伝搬し、falseで伝搬しません。

| 設定項目 | 標準値 | 意味 |
| --- | --- | --- |
| `network.bgpRoutePropagation.agw` | `true` | AppGW用RTへGateway由来経路を伝搬。true=伝搬する、false=しない。 |
| `network.bgpRoutePropagation.apim` | `true` | APIM用RTのルート伝搬。 |
| `network.bgpRoutePropagation.management` | `true` | 管理VM用RTのルート伝搬。デフォルトルートのnext hopやピアリングとは別。 |
| `network.appGatewayZones` | 全環境：`[]`（Azureの自動配置） | AppGW用Standard公開IPの可用性ゾーン番号。`gateway.zones`と揃える。 |
| `network.dnsTtl` | `300` | 作成するPrivate DNSレコードのTTL、秒。1〜86400。 |

NSGは全サブネットの通信要件に対応する固定の初期集合をBicepで作成し、送信元・宛先には構築したサブネットCIDRと割当IPを組み込みます。AppGWは公開TCP80／443を別々に許可し、同じVNetのFirewall公開IP `/32`からのHTTPSも独立した規則にします。gRPC専用のTCP8443入口は作成しません。`network.clientAddressPrefixes`・`certificatePublicProbeEnabled`・`dnsServers`・`operatorAddressPrefixes`・`operatorProtocol`・`operatorPorts`・`ntpAddressPrefixes`・`ntpFqdns`・`managementAdditionalSecurityRules`・`apimKeyVaultAccessEnabled`と`network.firewall.dnsServers`は入力項目から削除しました。以前のJSONから取り除いてください。APIMからKey VaultへはPrivate Endpointを使います。Windows管理VMへのTCP 3389は、`bastion` モードでは `AzureBastionSubnet`、`private` モードでは `management.rdpSourceCidrs` で指定した既存踏み台から、管理VMのプライベートIP `/32` に許可します。企業のIP制限・ハブ接続・独自DNSに合わせる変更は構築後にAzureポータルで行い、再構築・再適用時には初期集合との差を再確認します。 [AppGW の固定 NSG 規則](../../operations/network-security-groups.md#appgwagw) · [管理 VM の固定 NSG 規則](../../operations/network-security-groups.md#管理vmmanagement)

ルート伝搬はGateway由来経路だけを対象とし、UDR・ピアリング・デフォルトルート変更とは別です。独立VNetには伝搬元Gatewayがないため、既定trueでもGateway由来の経路はありません。Azureの否定形属性へはBicep内部で反転します。[ルート伝搬](https://learn.microsoft.com/en-us/azure/virtual-network/manage-route-table)

標準構成では、AppGWと公開IPの `zones` を配備時に省略します。両方とも、可用性ゾーンに対応するリージョンではAzureが自動でゾーン冗長に配置します。可用性ゾーンのないリージョンではリージョン内配置になります。ゾーン番号を明示する場合は、AppGWと公開IPの指定を揃えます。 [AppGW v2の可用性ゾーン](https://learn.microsoft.com/en-us/azure/reliability/reliability-application-gateway-v2#configure-availability-zone-support) · [Standard公開IPの可用性ゾーン](https://learn.microsoft.com/en-us/azure/virtual-network/ip-services/public-ip-addresses#availability-zone)

企業ハブへの接続・DNS・中央ゾーン・出口・ルート伝搬の変更は[ハブ＆スポークの参考資料](../../tips/hub-spoke.md)で確認します。

#### Firewallの機能設定（network.firewall）

規則の作成有無・任意追加規則・追加FQDNは公開設定にしません。廃止した`apimAdditionalNetworkRules`・`managementAdditionalNetworkRules`・`apimAdditionalApplicationRules`・`managementAdditionalApplicationRules`・`apimAllowedFqdns`・`managementAllowedFqdns`は、config／paramsの空値も拒否します。[固定初期集合と内部宛先生成](parameters.md#ネットワーク監査の接続設定)を確認してください。

APIMの承認済み証明書到達性と正規API宛先、管理VMの構築先と、証明書用の専用ACA環境からACME・DNS管理API・Private Endpointへ接続する規則を組み込みます。API生成先0でもAPIM規則を空宛先で送信せず、既存証明書規則と重複する基底を維持します。証明書directory、API正本、アプリ登録と以下のSKU／IDPSモード等は維持します。独立した`snatPrivateRanges`・`idpsPrivateRanges`・`bypassTrafficSettings`入力は空値でも拒否します。ネットワーク規則のSNAT除外は`IANAPrivateRanges`と構築VNetの`addressSpaces`です。Premium IDPSの内部分類はRFC1918と構築VNetのCIDRからAppGWサブネットを除いて生成し、初期bypassは空に固定します。

| 設定項目 | 標準値 | 意味 |
| --- | --- | --- |
| `network.firewall.sku` | 全環境：`"Premium"` | TLS検査とIDPSを有効にするためPremiumを使う。 |
| `network.firewall.threatIntelMode` | `"Alert"` | 脅威情報のAlert=検知、Deny=遮断、Off=無効。 |
| `network.firewall.idpsMode` | 全環境：`"Deny"` | PortalではAlert and Deny。検知した通信を遮断する。 |
| `network.firewall.signatureOverrides` | 全環境：`2867361`、`2867435` を `"Alert"` | 正常なAI API通信で誤検知を確認した2署名は、検知を記録して通信を継続する。他の署名には全体の `"Deny"` を適用する。 |
| `network.firewall.zones` | 全環境：`[]` | Firewallとその公開IPのゾーン指定を省略し、Azureに割り当てを任せる。明示指定する場合は両方に同じゾーンを渡す。 |

Firewallのゾーン対応と新規配備の容量条件は構築するリージョンで確認します。 [Firewallの容量制約](https://learn.microsoft.com/en-us/troubleshoot/azure/firewall/firewall-known-issues#current-capacity-constraints) · [可用性ゾーンの設定](https://learn.microsoft.com/en-us/azure/firewall/deploy-availability-zone-powershell)

#### サービス（services）

| 設定項目 | 標準値 | 意味 |
| --- | --- | --- |
| `services.apimSkuName` | `prod`・`stg`：`"Premium"`／`dev`：`"Developer"` | APIM classicのDeveloper/Premium。環境名による切替なし。 |
| `services.vaultSkuName` | `"standard"` | Key Vaultのstandard/premium。 |
| `services.vaultRetentionDays` | 全環境：`90` | Key Vault論理削除の保持日数、7〜90。 |
| `services.vaultPurgeProtection` | 全環境：`true` | Key Vaultの完全削除保護。trueは保護。撤去でも保護を回避しない。 |
| `services.projectDisplayName` | `"egakumi"` | 4つの Foundry プロジェクトの表示名の共通部分。各プロジェクトで `(language)`、`(audio)`、`(creative)`、`(workflow)` を添える。 |
| `services.projectDescription` | `"Shared project for model, agent, and tool capabilities."` | Foundry プロジェクトの共通の説明。 |
| `services.speechEnabled` | `true` | APIMのMIへ対象FoundryのSpeech権限を付与。音声モデル全体の配備フラグではない。 |
| `services.grantApimFoundryModelsAccess` | `true` | APIMへ対象Foundryの非OpenAIモデル用の組み込み利用権限を付与。 |
| `services.grantApimSecretAccess` | 全環境：`false` | API定義にバックエンド資格情報の `keyVaultHeader` を許可する。参照先はAPIM専用Vaultのバージョンを含まないSecret URI。`core-` で始まるSecret名は基盤の内部用。 |
| `services.modelDeployments` | [初期候補38モデル](../gateway/api-contracts.md#初期38モデルとapioperationの対応) | Foundry の個別配備で `foundry` のアカウントを選び、そのリージョンで提供される `GlobalStandard` の最新 GA 版を新規配備。実カタログ、配備数、利用枠を配備前に照合。 |

初回候補はlanguageに17件、audioに5件、creativeに7件、workflowに9件です。各Foundryの上限は32件です。手動配備を含めて配備先の残枠を確認します。
テキストPIIはlanguageのAzure Language API、TTSはaudioのAzure Speech API、文書OCRはdocumentのDocument Intelligence APIを使います。
文書解析Gatewayは提供元のモデルIDを受け取り、モデルの利用可否を提供元へ任せます。Portal画面の標準選択肢は`prebuilt-read`・`prebuilt-layout`の2種類を維持し、Gatewayの受付とは分けて扱います。これらはDocument Intelligenceのサービスモデルであり、Foundryモデルの追加配備ではありません。Speech・Language・モデル配備の区分は
[モデルと専用サービスの整理](../gateway/foundry-model-catalog.md#モデル配備とazureの専用サービス)を参照してください。

#### Key VaultとPrivate Endpointの命名

| 用途 | Key Vault | Private Endpoint |
| --- | --- | --- |
| 業務用 | `kv-<環境名>-<製品名>` | `pep-<環境名>-<製品名>-kv` |
| APIM専用 | `kv-<環境名>-<製品名>-api` | `pep-<環境名>-<製品名>-kv-api` |
| 公開TLS証明書用 | `kv-<環境名>-<製品名>-tls` | `pep-<環境名>-<製品名>-kv-tls` |

環境名は最大4文字、製品名は最大12文字です。用途の接尾辞を含むKey Vault名は最大24文字です。Key Vault名はAzure全体で一意である必要があります。 [Azureの命名規則](https://learn.microsoft.com/azure/azure-resource-manager/management/resource-name-rules#microsoftkeyvault)

#### 構築後にClaudeを手動追加する場合

Claudeのモデル・APIはAzureポータルで追加します。配備条件、APIM、WAF、監査は [Claudeの手動公開手順](../../operations/claude-messages.md#構築後にclaudeをguiで追加する) を参照してください。

#### 公開入口（gateway）

共通認可の購読キーヘッダーは資材固定の`api-key`です。Bearerは認証時に`Gateway.Invoke`を検証します。例外の購読キーはその購読と利用範囲を検証します。Graphの本人接続にはBearerでOBO、購読キーでCMを利用します。 [Gatewayの共通認証](../identity/gateway-authentication.md#受信するキー)

公開入口はAppGWのHTTP／HTTPSです。AppGWが`X-Core-L7-Ingress`を上書きし、APIMの共通ポリシーが入口証明を常設で検査します。APIMへ直接届く要求の拒否は実機試験でも確認します。

WAFの要求本文を検査しないGatewayの9用途は、[入力契約](../../../apps/api-gateway/waf-input-contracts.json)の`disabledGatewayProfiles`で固定します。本文検査を維持するPortal等の項目別除外は[除外定義](../../../apps/api-gateway/waf-data-exclusions.json)で確認します。[用途別のポリシー構成](../../testing/waf-compatibility.md#用途別のポリシー構成)も参照してください。


APIMはシステム割り当てマネージドIDで専用Vault `kv-<環境名>-<製品名>-api` のNamed Valueを解決します。専用Vaultは `publicNetworkAccess: Disabled`、`defaultAction: Deny`、`bypass: AzureServices` を設定し、APIM管理面の信頼済みサービス例外とVault単位のRBACを組み合わせます。Brokerは共有鍵のSecret単位でこのVaultを参照します。業務用VaultにはPortal・Brokerの本人認証用の秘密を保持します。AppGWは専用のユーザー割り当てIDで公開TLS用Vaultの対象証明書を参照します。 [Vaultと証明書の受入確認](../../testing/network-security-validation.md#公開tls用key-vaultの分離) · [APIMの管理IDとKey Vault](https://learn.microsoft.com/azure/api-management/api-management-howto-use-managed-service-identity)

| 設定項目 | 標準値 | 意味 |
| --- | --- | --- |
| `gateway.skuName` | `"WAF_v2"` | AppGWのWAF_v2/Standard_v2。 |
| `gateway.zones` | 全環境：`[]`（Azureの自動配置） | AppGW本体の可用性ゾーン番号。公開IP側の `network.appGatewayZones` と揃える。 |
| `gateway.wafMode` | `"Prevention"` | 共通ポリシーの動作モード。管理対象のAI経路はPreventionに固定。 |
| `gateway.wafCustomRules` | `[]` | 追加WAF custom rule配列。 |
| `gateway.wafExclusions` | `[]` | WAF検査除外配列。 |
| `gateway.backendRequestTimeoutSeconds` | `600` | AppGWのバックエンド応答待ち秒、1〜86400。 |
| `gateway.wafMaxRequestBodySizeInKb` | `2000` | base・認証等の本文上限、KiB。管理対象AIパスではサイズ強制を解除。 |
| `gateway.wafRequestBodyInspectLimitInKb` | `2000` | base・認証等の本文検査枠、KiB。通常AI入力で本文検査が有効な経路は2000 KiB固定。検査を無効にした経路には適用しない。 |
| `gateway.wafFileUploadLimitInMb` | `4` | base・認証等のmultipartファイル上限、MiB。管理対象AIパスでは強制しない。 |
| `gateway.realtimeControlEnabled` | `true` | Realtimeの所有者確認・停止制御用の鍵等を準備。 |

AppGWは公開側のHTTP/2を受け付け、内部APIMとPortalへはFirewallのTLS検査を経由してHTTPS 443で転送します。APIMの`Microsoft.WindowsAzure.ApiManagement.Gateway.Protocols.Server.Http2`は文字列`"false"`に固定します。

API公開前には、通常HTTP用の配備出力`ingressSecrets`と、常設L7入口証明のKey Vault参照・Named Value・AppGW rewrite・APIM検査が整合することを確認します。不一致の基盤へは公開せず、基盤の入口設備を先に揃えます。Realtime・文書ジョブの所有者署名鍵の準備条件は維持します。

#### 共通認証・OAuth・Portal初期設定


| config側の設定 | 標準初期値・扱い |
| --- | --- |
| `gateway.authentication.entra.userLimits` | requestRate=1000／60秒、tokensPerMinute=null、tokenQuota=null |
| `gateway.authentication.credentialLogin` | providerNames=`["graph-delegated"]`と共通セッション値。明示transactionLifetimeSeconds=600秒を保持 |
| `credentialProviders.graphDelegated` | displayName=`Delegated Graph connection`、定義済みのGraph委任scope、全プロファイルで12プール・各8,000件の接続登録枠 |
| `credentialProviders.additional[]` | name・displayName・identityProvider・scopesとプロトコル別定義。params側登録と1対1照合 |

Graphと本人接続窓口のClient IDはparamsに、標準の秘密ファイル参照はconfigに設定します。標準Graph名・プロトコル・tenant・Graph URL・本人ID契約は資材固定です。追加の接続設定は、対応するプロバイダー登録と合わせて確認します。

APIの初回公開は標準定義を使います。Azureポータルから業務APIを追加する手順は [運用手順](../../operations/README.md) を参照してください。

#### Windows 管理VM（management）

管理 VM は Windows Server 2022 Datacenter: Azure Edition (x64 Gen2) の Desktop Experience と、Microsoft Entra ID の RDP 認証を使います。初期構築時に作成したローカル管理者はゲストの初期化で無効化します。Windows Time で Azure ホスト時刻を同期し、Windows 用 AMA と DCR でログオン・ログオフ、RDP、更新結果の指定イベントと性能を収集します。 [管理 VM の本人接続と復旧](../../operations/management-vm-access.md) · [Azure の Windows VM 時刻同期](https://learn.microsoft.com/azure/virtual-machines/windows/time-sync)


| 設定項目 | 標準値 | 意味 |
| --- | --- | --- |
| `management.vmSize` | `"Standard_D2s_v5"` | VM サイズ。リージョン・利用枠・イメージとの適合を配備前に確認。 |
| `management.diskControllerType` | `"SCSI"` | SCSI/NVMe。使用するサイズとイメージに合わせる。 |
| `management.imageReference.publisher` | `"MicrosoftWindowsServer"` | Windows Server Marketplace イメージの発行者。 |
| `management.imageReference.offer` | `"WindowsServer"` | Windows Server の製品。 |
| `management.imageReference.sku` | `"2022-datacenter-azure-edition-hotpatch"` | Desktop Experience を含む Windows Server 2022 の SKU。 |
| `management.imageReference.version` | `"latest"` | 選択リージョンで具体版へ解決して配備する。Marketplace の具体版も指定可能。 |
| `management.osDiskSizeGB` | `128` | OSディスク容量、GiB。現資材は128〜4095。 |
| `management.osDiskSku` | `"StandardSSD_LRS"` | OSディスクのStandard_LRS/StandardSSD_LRS/Premium_LRS。 |
| `management.enableAcceleratedNetworking` | `true` | 高速ネットワーク。サイズ・イメージの対応を検査。 |
| `management.encryptionAtHost` | `true` | ホストでの暗号化。 |
| `management.patchAssessmentMode` | 全環境：`"AutomaticByPlatform"` | Windows 更新の評価。 |
| `management.patchMode` | 全環境：`"AutomaticByPlatform"` | Windows 更新の適用。既定の方式では Hotpatch を有効にする。 |

#### 監視・監査（monitoring）

Foundryの本文トレースを使う場合は、本文の保存先と閲覧権限を確認してから、対象プロジェクトをApplication Insightsへ接続します。認証には `ProjectManagedIdentity` を使用します。基盤はlanguageプロジェクトのマネージドIDに、基盤のApplication Insightsをスコープとする `Monitoring Metrics Publisher` を付与します。別のApplication InsightsやHosted agentの送信IDを使う場合は、それぞれの送信権限と実際の着信を確認します。Application Insightsのローカル認証を受入後に無効化すると、正式CLIの再配備はその設定を維持します。 [本文監査と認証の手順](../../operations/foundry-agent-audit.md) · [FoundryトレースのEntra認証](https://learn.microsoft.com/azure/foundry/observability/how-to/trace-ingestion-entra-authentication)

| 設定項目 | 標準値 | 意味 |
| --- | --- | --- |
| `monitoring.retentionInDays` | `90` | Log Analytics保持日数、90〜730。 |
| `monitoring.workspaceDailyQuotaGb` | `-1` | 日次取り込み上限、GB。-1は上限なし。 |
| `monitoring.auditStorageSku` | 全環境：`"Standard_GRS"` | 監査Storageの冗長化SKU。 |
| `monitoring.auditImmutabilityMode` | `prod` は `"Locked"`、`stg` と `dev` は `"Unlocked"` | 本番は不可逆の保持ロックを設定する。検証環境は撤去時に設定と一致する `Unlocked` ポリシーを解除する。[撤去手順](../../operations/teardown.md#撤去する) |
| `monitoring.auditRetentionDays` | `prod` は `2557`、`stg` と `dev` は `21` | 監査Blobの保持ポリシーと、本文監査索引を作成後の日数で削除する条件に使う。監査本文は通常運用で設定期間を過ぎてから削除する。 |
| `monitoring.auditPayloadTiers` | `prod` は `1`・`1095`・`30`、`stg` と `dev` は `1`・`16`・`2` | `coldAfterCreationDays` はColdへ移すまでの作成後日数。`archiveAfterModificationDays` と `archiveAfterTierChangeDays` はArchiveへ移すために両方満たす最終更新後・最終層変更後の日数。 |
| `monitoring.appInsightsDailyCapGb` | `100` | Application Insightsの日次上限。Log Analyticsの上限と独立する。 |
| `monitoring.appInsightsIngestionWarningGb` | `80` | 日次取り込み量の警告値。課金停止上限ではない。 |
| `monitoring.enableLogAlerts` | 全環境：`true` | ログ検索アラートを有効化。着信・権限の反映後に発報を確認する。 |

#### 公開証明書（certificate）

| 設定項目 | 標準値 | 意味 |
| --- | --- | --- |
| `certificate.mode` | `"dnsPlugin"` | Azure Public DNSとUAMIを使い、専用ACAの公開TLS JobでDNS-01による取得・更新を行う。dnsPlugin固定。 |
| `certificate.certificateName` | `"tls-public"` | Key Vault内の証明書名。 |
| `certificate.directory` | `"production"` | production/staging。staging証明書は公開ブラウザーで信頼されない。 |
| `certificate.renewBeforeDays` | `30` | 期限の何日前から更新するか。 |
| `certificate.checkEveryHours` | `12` | 更新要否を確認する間隔、時間。 |
| `certificate.moduleVersion` | `"4.34.0"` | 固定するPosh-ACMEの版。 |
| `certificate.dnsSleepSeconds` | `60` | DNS反映待ち秒。 |
| `certificate.validationTimeoutSeconds` | `120` | DNS検証待ちの上限秒。 |
| `certificate.minimumValidDays` | `7` | 取り込む証明書に必要な残日数。renewBeforeDays以下。 |

#### モデル配列の要素（services.modelDeployments[]）

この表の短い名前は実行時に解決される `services.modelDeployments[]` 配下です。[初期候補38モデル](../gateway/api-contracts.md#初期38モデルとapioperationの対応) の配備名・モデル名・形式は [Foundryのモデル設定](../../../apps/foundry/models.json) で管理します。版・容量・利用枠名は Foundry の個別配備時に Azure の情報から解決します。Gateway と Portal は、標準 API 定義とモデル能力表から操作ごとの候補を取得し、通常の反映時は Azure 上の配備、オフライン計画では同じ環境の配備記録と照合します。 [標準API定義](../../../apps/api-gateway/apis/) · [操作ごとのモデル候補](../gateway/api-definitions.md#操作ごとのモデル候補)

| 設定項目 | 標準値 | 意味 |
| --- | --- | --- |
| `name` | モデルごとの正式名。Decisionは`decision-1.1` | 実配備名。原則modelNameと一致させ、Microsoft形式だけ別名を許す。英数字開始、英数字・`_`・`.`・`-`の1〜64文字。 |
| `foundry` | `foundryLanguage` | `foundryLanguage`はlanguage、`foundryAudio`はaudio、`foundryCreative`はcreative、`foundryWorkflow`はworkflow。モデルを呼ぶAPI定義の接続先も同じ値に揃える。 |
| `modelName` | モデルごとの正式名 | カタログ上の正式モデル名。 |
| `modelFormat` | OpenAI／Cohere／Black Forest Labs／Microsoft | 提供元の正式な大文字小文字。Claude の配備は[手動手順](../../operations/claude-messages.md)を使う。 |
| `modelVersion` | `GlobalStandard` で提供される最新 GA 版 | 新規配備前に推論と SKU の提供終了日を照合し、選定した具体的な版を設定。 |
| `skuName` | `GlobalStandard` | 標準の新規配備はこの SKU で使える GA 版がある候補を対象にする。 |
| `versionUpgradeOption` | NoAutoUpgrade | 自動版更新を行わない。 |
| `quotaUsageName` | 選んだ SKU の Azure カタログに記載された利用枠の識別子 | 同じ利用枠プールの配備は合算して検査。 |

Foundry の個別配備は、クォータの空きと Azure の配備可能量の両方から `capacity` を決めます。既存配備では容量の増加を扱います。個別の明示的な容量変更は Microsoft Foundry ポータルで行います。 [初期容量とクォータ](capacity/foundry.md) · [配備容量の変更手順](../../operations/foundry.md#容量だけを変更する)

## 監査ログの設定

標準configの `monitoring` でLog Analyticsの保持日数、監査Storageの冗長性、保持日数とWORMを設定します。APIの監査メタデータとFoundryの本文トレースの収集範囲は[監査設計](../audit/audit-log-design.md)を参照します。

## FirewallのTLS検査を準備する

初回発行は [第05章の azd up](../../setup/05-build-infra.md) が実行します。証明書の構成・更新・権限は [Firewall CAのライフサイクル](../architecture/firewall-ca-lifecycle.md) を参照してください。

## configを変更する場合の確認

- 選んだ正本をparamsの`configFile`から参照している。
- 選んだ配備名・SKU・版をFoundryの配備記録で確認し、APIの公開計画・Portal掲載に使う配備名を照合した。
- 監査保持・削除保護を、構築後の運用／撤去方針に合わせて確認した。
- 同じparamsで`configuration.py validate`が成功する。

[初回構築の手順に戻る](../../../README.md#新規クローンから構築する)
