# NSG規則にしない基盤通信

[通信要件](network-communication-requirements.md) · [NSG設計](network-security-design.md) · [Firewall設計](firewall-policy-design.md) · [検証・実証結果の管理](../../testing/network-security-validation.md) · [保守の共通確認](../../operations/common.md)

初期構築は独立VNet、Azure提供DNS、APIMの外部NTPとWindows管理VMのAzureホスト時刻同期を使用する。NSGでは、構築したサブネットCIDRと割当IPを使って業務・保守・Azure基盤への通信を明示する。一方、同じホスト内の処理、Azureの基盤例外、サービス内部の処理は、通常のNSG Allowの名前・優先度・IP／ポートへ置き換えない。本書はその通信要件と成立条件を記録する。

NSGは状態を保持するため、許可された接続への応答だけを理由に逆方向Allowを追加しない。Azure提供DNSやIMDSには専用のサービス・タグによる制御もある。通常の`deny-any-ingress`／`deny-any-egress`で、以下のすべてを遮断できるという設計にはしない。[NSGの評価と基盤サービス](https://learn.microsoft.com/en-us/azure/virtual-network/network-security-groups-overview)

以下のIDは通信設計の照合用であり、Azureに作成するルール名ではない。仕様・資材の照合と、実環境の稼働確認は分ける。実URL、ヘッダー、トークン、診断SASや実測結果は公開文書へ転記せず、環境の保護された証跡領域で扱う。

## Container Appsサブネット

| 設計ID | 通信要件との対応 | 送信元 → 宛先 | プロトコル／ポート | NSGでの扱い |
| --- | --- | --- | --- | --- |
| `B-ACA-18` | App・Jobの管理ID取得 | Portal、Broker、証明書Job等のクライアント → ACAが提供する`IDENTITY_ENDPOINT` | 内部RESTのHTTP GET。接続先・ポートは提供URLから取得 | 固定IP／ポートのAllowを作らず、名前・優先度も割り当てない |
| `B-ACA-19` | `CA-P10`、`PE-P02`のACA発問い合わせ | ACAのresolver → Azure提供DNS | UDP／TCP 53、[Azure提供DNSの共通アドレス](https://learn.microsoft.com/en-us/azure/virtual-network/what-is-ip-address-168-63-129-16) | 通常DNS Allowと`AzurePlatformDNS`専用Denyを初期集合へ追加しない |
| `B-ACA-20` | `CA-P15` | ACAのmanaged基盤 → 管理サービス | 個別の完全な宛先・ポート・顧客NSG評価区間は未確定 | 追跡記録を維持し、推測した専用Allow・作成フラグを追加しない |

### ローカル管理IDの取得

ACAは`IDENTITY_ENDPOINT`と`IDENTITY_HEADER`を実行環境へ供給する。[管理IDのREST仕様](https://learn.microsoft.com/en-us/azure/container-apps/managed-identity#rest-endpoint-reference)に従い、Azure Identity SDKで用途別の構築済み管理IDを選ぶ。URL・ヘッダーの実値をparams／configへ追加したり、VM用IMDSの固定IPをACAへ流用したりしない。具体的なloopback IP・固定ポート・全処理のNSG非適用を一律に保証する公開契約としても扱わない。

資材上の対応は、[Portal SQL接続](../../../apps/portal/lib/auth-database.ts)、[Portalの試用資格情報暗号化](../../../apps/portal/lib/api-auth/settings.ts)、[Broker SQL接続](../../../apps/credential-broker/credential_broker/store.py)、[Broker CM操作](../../../apps/credential-broker/credential_broker/cm.py)の`ManagedIdentityCredential`と、アプリ／Jobの管理ID割当である。`AZURE_CLIENT_ID`等の用途別ID選択は維持する。

トークン要求の対象URIは、ローカル取得時の接続先ではない。取得後のSQL、ARM、Entra、Graph等への要求は、それぞれの接続要件・NSG／Firewall・RBACで扱う。対象機能の設定は後続処理を変え得るが、ローカル管理ID取得用のNSG作成フラグにはしない。

運用確認では、対象アプリとJobが意図した管理IDを使用し、後続サービスの認可を通過することを確認する。実行環境のヘッダーやトークンを表示して確認する方法は使わない。

### Azure提供DNS

[ネットワーク資材](../../../infra/modules/network/network.bicep)はVNet DHCPのDNSを空配列、Firewall Policyの上流DNSを空配列へ固定し、Firewall DNS proxyを維持する。DNSサーバーを変更する公開params／configは設けない。

Azure提供DNSへの問い合わせは、通常のNSG規則では制限されず、`AzurePlatformDNS`を明示対象とする規則で制御できる。[Azure共通IPの仕様](https://learn.microsoft.com/en-us/azure/virtual-network/what-is-ip-address-168-63-129-16#scope-of-azure-platform-virtual-ip)を、カスタムDNSやあらゆる宛先の53番通信へ一般化しない。

Private DNS zone、VNet link、PEのDNS zone groupが正しい回答を作る条件は別に必要である。名前解決成功と、その回答IPへのNSG／Firewall／経路・TLS・認可の成功も別に確認する。[ACAのDNS要件](https://learn.microsoft.com/en-us/azure/container-apps/private-endpoints-with-dns#custom-dns)

### managed基盤の保守

公開済みのMCR、Azure Front Door FirstParty、ARM、Entra、Monitor等の必要通信は、採用済みNSG規則へ対応付ける。未公開または個別条件が未確定の保守処理を、新しい宛先・ポートの推測で補わない。ACAのネットワーク形態・サービス更新・レジストリ依存によって要求が変わり得る。[ACAの送信要件](https://learn.microsoft.com/en-us/azure/container-apps/firewall-integration#outbound)と[Azure Firewallとの統合](https://learn.microsoft.com/en-us/azure/container-apps/use-azure-firewall)を参照する。

Portal用とCredential Broker用の各ACA環境では、必要な通信を明示してから受信・送信の末尾で拒否する。同一サブネット内の基盤通信は双方に明示し、Azure提供DNSの例外は維持する。パッケージの公開HTTPSは固定UDRでFirewallへ転送し、その宛先制御に従う。ACRのログインと専用データエンドポイントは構築したPrivate EndpointのIPへ接続する。

新規構築後はイメージ取得、App／Jobの起動、スケール、監視、基盤更新と障害復旧を確認し、成功した範囲を記録する。[検証と受入条件](../../testing/network-security-validation.md#実環境の受入確認) · [ACRのPrivate Link](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-private-endpoints)

## 管理VMと一時Linuxワーカーの基盤通信

| 設計ID | 通信要件との対応 | 送信元 → 宛先 | プロトコル／ポート | NSGでの扱い |
| --- | --- | --- | --- | --- |
| `B-MGMT-12` | VM上で動作するAzure Monitor Agentなどの管理ID取得 | 管理VM内のMI利用者 → VM IMDS | HTTP／TCP 80、VM IMDSの `/metadata/identity/oauth2/token` | 通常Allowを作らない。専用`AzurePlatformIMDS`制御とguest条件を区別 |
| `B-MGMT-13` | `R02` | Windows VM Agent、一時LinuxワーカーのVM Agent → Azure WireServer | TCP 80、32526、Azure共通ホストアドレス | Azureのホスト通信。ゲスト側の到達性を確認 |
| `B-MGMT-14` | `R01` | DHCP client → Azure DHCP service、および逆方向 | client UDP 68 → server UDP 67、server UDP 67 → client UDP 68 | 両方向を通信記録に残し、通常Allowを作らない |
| `B-MGMT-15` | `R40`、`PE-P02`の管理VM発問い合わせ | guest resolver → Azure提供DNS | UDP／TCP 53、Azure共通ホストアドレス | 通常Allowを作らず、`AzurePlatformDNS`専用Denyも初期不作成 |
| `B-MGMT-16` | Windowsログオンの監査 | WindowsのSecurityログ → 同じVMのAMA | Windows Event Logチャネル | DCRを対象VMに関連付け、保存ログへの到着を確認 |
| `B-MGMT-17-TIME` | `R20`のホスト時刻 | Azure仮想ホスト → Windows Time Service | Hyper-Vの時刻同期連携 | VM内の時刻同期元を確認 |
| `B-MGMT-17-DISK` | `R37`のattached OS Disk部分 | guest OS／アプリ → 接続済みManaged OS Disk | 仮想disk controllerを通るblock I/O。IP／ポートなし | guest Storage HTTPS443やprovider内部IPのAllowに置き換えない |
| `B-MGMT-17-BOOT` | `R37`のmanaged boot diagnostics収集・保存部分 | Azure Compute基盤 → managed diagnostics保存先 | 基盤のconsole output／screenshot収集・保存。顧客NICのIP／ポートとして定義しない | guest Storage443やAgent hostchannelへ推測対応付けしない |

### 管理VMのIMDS

Azure Monitor Agentなど、VM上で管理IDを使う処理はVM IMDSへ接続する。IMDSにはprimary NICとprimary IP、guest DHCP、経路、プロキシ回避の条件がある。必要な場合は`AzurePlatformIMDS`専用タグとゲスト内のFirewall・経路を確認する。 [VM IMDSの仕様](https://learn.microsoft.com/en-us/azure/virtual-machines/instance-metadata-service) · [AMAの管理IDとネットワーク要件](https://learn.microsoft.com/en-us/azure/azure-monitor/agents/azure-monitor-agent-requirements)

証明書の初回発行・定期更新は専用のACA Jobが実行する。JobはACAの管理IDエンドポイントを使用し、用途別のIDでAzure DNS、Key Vault、結果Blobに接続する。初回イメージのビルドと非公開ACRへの登録は専用サブネットの一時Linuxワーカーが実行する。 [証明書Jobの構築と運用](../../operations/certificate-jobs.md)

### Agentとホストの管理通信

Windows VM AgentとLinux VM Agentのホスト通信は、[Azure共通IP](https://learn.microsoft.com/en-us/azure/virtual-network/what-is-ip-address-168-63-129-16)のTCP80／32526を使用する。これらは通常NSGによる制限とUDRの対象外であり、guest local Firewallでは妨げない。IPが同じでも、DNS53、DHCP、LB probeは別機能である。

[VM資材](../../../infra/modules/management/management.bicep)はVM Agent、Entra login拡張、AMA、DCR関連付けを構成し、[監査設定](../../../infra/modules/management/management-audit.bicep)はManaged Run Commandを利用する。証明書の初回発行と更新は[証明書用Container Apps Job](../../../infra/modules/certificates/certificate-jobs.bicep)が実行する。Run CommandはComputeの管理APIとVM Agentを利用する。

エージェントと拡張はAzureホスト通信を使用する。搭載エージェントの版、拡張配備とRun Command実行を受入で確認する。 [Windows VMの拡張とAgent](https://learn.microsoft.com/en-us/azure/virtual-machines/extensions/features-windows) · [Linux VM Agent](https://learn.microsoft.com/en-us/azure/virtual-machines/extensions/agent-linux)

### DHCPと標準DNS

Azure DHCPはNSGの基本サービス例外として扱う。最初のIP取得前から必要になるため、取得後の管理VM `/32`だけで許可する通常NSG規則へ置き換えない。client68／server67の両方向を記録し、初回broadcast、更新時のunicast／rebind、server IDやpeer IPは実測なしに固定しない。[DHCPv4の仕様](https://www.rfc-editor.org/rfc/rfc2131)

[NIC資材](../../../infra/modules/management/management.bicep)のAzure private IP割当方式と、guestがDHCPでネットワーク構成を受け取る条件は区別する。運用確認にはguest DHCPの有効性、lease／更新、primary NIC／IP、経路、local Firewallを含める。DHCPが通る理由を、確立済みNSG接続へのstateful返信だけで説明しない。

管理VMのDNSも、ACAと同じAzure提供DNSの例外を使用する。guest resolver、stub／cache、local Firewall、Private DNSの回答構成と実名前解決は個別に確認する。Firewall自身の上流DNSと、管理VMのDNS問い合わせは同じ通信として扱わない。[Private DNSのVNet link](https://learn.microsoft.com/en-us/azure/dns/private-dns-virtual-network-links)

### Windowsのログオン監査

[Windowsゲスト設定](../../../infra/guest/configure-management-windows.ps1)はログオンとログオフの監査を設定する。AMAはDCRで指定したSecurityイベントを収集する。VM内のイベント生成、DCR関連付け、Azure Monitorへの送信、保存ログでの照会を確認する。

### 管理VMのAzureホスト時刻とAPIMの外部NTP

Windows管理VMは `VMICTimeProvider` を有効にし、`NtpClient` を無効にする。ゲスト設定が `w32tm /query /source` でホストを同期元として確認する。 [ゲスト設定](../../../infra/guest/configure-management-windows.ps1) · [Azure Windows VMの時刻同期](https://learn.microsoft.com/en-us/azure/virtual-machines/windows/time-sync)

Windows管理VMの時刻同期は仮想ホスト連携を使用する。APIMは外部NTPを使用し、NSG328とFirewallの`allow-apim-ntp`がUDP123を許可する。受入では管理VMの同期元、同期状態と時刻精度、APIMの時刻と診断をそれぞれ確認する。 [ネットワークの受入確認](../../testing/network-security-validation.md#実環境の受入確認)

### Managed OS Disk

[VM資材](../../../infra/modules/management/management.bicep)の接続済みOS Diskの通常I/Oは、仮想block deviceを通る処理である。[Managed Diskの仕様](https://learn.microsoft.com/en-us/azure/virtual-machines/managed-disks-overview)に従い、`diskControllerType`、OS Disk SKU／容量、`encryptionAtHost`、VMサイズ・image互換性の入力を維持する。これらをNSG作成有無の入力へ転用しない。

接続済みディスクのI/Oは仮想disk controllerを通る。import／export、backup／restoreを追加するときは、方式ごとの通信先と認可を確認する。 [Managed Diskのimport／exportにPrivate Linkを使用する](https://learn.microsoft.com/en-us/azure/virtual-machines/disks-enable-private-links-for-import-export-portal)

運用では実driver／deviceとI/Oを確認する。将来データ転送やbackupを導入する場合は、方式・実行主体・接続先・認可を別途評価する。provider内部の未公開IP／portを通常NSGへ推測追加しない。

### Managed Boot Diagnostics

[VM資材](../../../infra/modules/management/management.bicep)は`bootDiagnostics.enabled: true`とし、`storageUri`を指定しないmanaged方式を使用する。記録対象はCompute基盤によるconsole output／screenshotの収集・保存である。[Boot Diagnostics仕様](https://learn.microsoft.com/en-us/azure/virtual-machines/boot-diagnostics)

診断データを閲覧する操作端末は取得用APIに接続し、APIが返すURIからデータを取得する。 [Boot Diagnosticsの取得](https://learn.microsoft.com/en-us/azure/virtual-machines/boot-diagnostics)

受入では操作端末の取得認可、返却URIへの到達と診断データの表示を確認する。管理VMへのRDPとBoot Diagnosticsの取得は別の接続である。

## Private Endpointサブネットの境界

`B-PE-15`は`PE-P01`のPE応答とサービス内部処理を区別する記録である。通常のPEはclientの接続先であり、許可された接続への応答はstatefulに扱う。応答専用Outbound Allowと、Foundry、Vault、ACR、SQL内部のbackup／HA／保守用の架空IP・portを追加しない。

この資材はPEサブネットの`privateEndpointNetworkPolicies`を`NetworkSecurityGroupEnabled`にして、client側からPEへの必要通信をNSGで評価する。provider内部処理が顧客PE NSGを通らないことと、PE経由のclient通信を制御できることは別である。[Private Endpointの仕様](https://learn.microsoft.com/en-us/azure/private-link/private-endpoint-overview)

## AzureFirewallSubnetのNSG非関連付け

`DESIGN-FIREWALL-SUBNET-NSG-001`として、`AzureFirewallSubnet`には顧客NSGを作成・関連付けしない。[公式FAQ](https://learn.microsoft.com/en-us/azure/firewall/firewall-faq)は、サービス中断を避けるためsubnet-level NSGを無効としている。[公式FAQソース](https://github.com/MicrosoftDocs/azure-docs/blob/main/articles/firewall/firewall-faq.yml)

[ネットワーク資材](../../../infra/modules/network/network.bicep)はFirewallサブネットに構築CIDRを配置し、NSGの関連付けを持たない。独自のNSG Inbound／Outbound規則・名前・優先度・作成switchを追加せず、この状態を再構築時にも維持する。[合成構築試験](../../../tests/network/test_parameter_ip_ownership.py)は、5つの対象サブネットへのNSG関連付けとFirewallサブネットの非関連付けを確認する。

`network.subnetPrefixes.firewall`のCIDRと、Firewall自身のSKU／IDPS／Policyは既存の用途を維持する。利用者通信は[Firewall Policy](firewall-policy-design.md)のNetwork／Application ruleで制御する。Azureが管理する不可視NIC-level NSGを、顧客資材のルールとして採番しない。今回、Firewall管理サブネット、管理Public IP、強制トンネルや新しいUDRを追加する判断は行わない。

## 再構築と運用確認の境界

基盤は固定NSG、標準DNS、APIMの外部NTP、Windows管理VMのホスト時刻同期、用途別管理ID、Agent／AMA／DCR、managed OS Diskとmanaged Boot Diagnosticsを構成する。企業ネットワークに引き渡すときは、運用側で変更するDNS、経路、時刻同期の責任範囲を確認する。

合成試験では資材の生成条件と変更範囲を検証する。実環境では、名前解決、管理IDの用途・認可、Agentの版とhostchannel、DHCP、AMAの実local転送と収集、時刻同期と保守復帰、Disk I/O、診断保存・閲覧を確認する。現在構成の受入確認と、未公開のACA内部保守wire・将来のレジストリ／Storage依存の留保を区別する。結果と制約は[検証文書](../../testing/network-security-validation.md)の保護実施票で管理し、文書化だけで実通信検証完了としない。
