# 構築後にハブ＆スポークへ切り替える

[README](../../README.md) · [初回構築の受入](../setup/12-verify-deployment.md) · [通信要件](../reference/architecture/network-communication-requirements.md)

独立 VNet で基盤、Gateway、Portal の構築と受入を完了してから、企業ハブへの接続が必要な環境で実施します。既存 VNet をスポークとして接続し、必要なルート、DNS、通信許可を保守時間内に変更します。企業ハブ側の設定は、そのネットワークの担当者と一緒に変更します。初回配備時点からハブ経由の通信が必須の環境では、構築方式を先に設計します。 [Azure のハブ＆スポーク構成](https://learn.microsoft.com/azure/architecture/networking/architecture/hub-spoke)

## 適用するケースを選ぶ

| 目的 | 変更するもの | サービスへの反映 |
| --- | --- | --- |
| APIM や管理 VM の外向き通信をハブ Firewall に集約 | [出口の変更](#1-外向き通信の出口を変更する) | UDR の変更で反映。既存セッションの切断を見込む |
| ハブの Resolver で社内名なども解決 | [DNS の変更](#2-ハブの-resolver-を利用する) | 転送ルールセットの利用では VNet の DNS サーバー設定を維持。DNS サーバーを直接変更する場合は、ACA の自動反映を確認し、APIM・管理 VM・App Gateway に新しい設定を取り込む |
| ハブで管理する Private DNS ゾーンを利用 | [ゾーンの集約](#3-private-dns-ゾーンを集約する) | 既存の Private Endpoint を使い、ゾーンリンク、DNS ゾーングループ、手動レコードを切り替える。DNS のキャッシュにより反映に時間がかかる場合がある |
| ExpressRoute／VPN からの学習経路を制御 | [BGP 伝搬の制御](#4-expressroutevpn-からの経路伝搬を制御する) | 必要なスポークのルートテーブルだけで伝搬設定を変更。経路の反映後に新規接続を確認する |

各ケースは組み合わせられます。ACA のインフラ用サブネットの移設・拡張や、リソースを別の VNet に移す必要がある場合は、企業接続の設計を見直します。 [ACA の VNet とサブネットの制約](https://learn.microsoft.com/azure/container-apps/custom-virtual-networks#subnet)

管理 VM の接続に会社の踏み台を使う場合は、[企業の踏み台への切替](management-jump-host.md)を参照します。

## 切替前の記録とハブ側の準備

1. 独立 VNet での受入結果を控えます。Azure ポータルでスポークの VNet、サブネット別のルートテーブル・NSG、Firewall Policy の名前解決と許可規則、Private DNS の VNet リンクとレコード、各 Private Endpoint の DNS ゾーングループを確認します。変更前の値と確認結果は `.local/<environment>/evidence/` に保管します。
2. ハブ・スポーク・接続先ネットワークの CIDR、利用するゲートウェイ、復路、出口の送信元 IP、中央 DNS の転送先を照合します。アドレスが重複し、既存サブネットの再採番が必要な場合は、接続前に設計を見直します。ACL で送信元 IP を制限している外部サービスは、新しい出口の IP から接続できるよう先に調整します。
3. ハブとスポークのピアリングを両方向で作成し、両側で接続状態を確認します。新たにゲートウェイを共有する場合は、[BGP 伝搬の制御](#4-expressroutevpn-からの経路伝搬を制御する)で必要な経路を準備してから共有を有効にします。Firewall／NVA が中継する場合は、転送されたトラフィックを受け取る側で必要な許可を設定します。ピアリングで広がる `VirtualNetwork` サービスタグの範囲と、ハブから APIM 内部 VIP・各 ACA へ直接アクセスできる範囲も確認します。 [VNet ピアリングの設定とゲートウェイ共有](https://learn.microsoft.com/azure/virtual-network/virtual-network-manage-peering) · [NSG の実効範囲](../reference/architecture/network-security-design.md)
4. ハブ側で許可・復路・DNS を用意した後、以下のケースを一つずつ適用します。各ケースで新規接続を試し、次の変更へ進む前に合否を記録します。

## 1. 外向き通信の出口を変更する

1. ハブ Firewall のプライベート IP を確認し、APIM／管理 VM のサブネットを送信元として、対象の外部バックエンドと Azure 基盤依存先への通信をハブ側で許可します。管理 VM を変更する場合は OS 更新も確認します。SNAT 後の送信元、関連する Private Endpoint の実効ルート、スポークへの復路を確認します。 [APIM classic の必須通信と強制トンネリング](https://learn.microsoft.com/azure/api-management/virtual-network-reference#routing)
2. Azure ポータルの対象ルートテーブルで、変更する側の `default-egress`（`0.0.0.0/0`）だけを編集します。次ホップの種類は **仮想アプライアンス**、アドレスはハブ Firewall のプライベート IP を指定します。

   | ルートテーブル | 変更時に合わせて確認する設定 |
   | --- | --- |
   | APIM の `rt-<stem>-apim` | `apim-management-direct`（`ApiManagement` 宛て → `Internet`）を保つ。監査中継との内部 HTTPS、Key Vault・Foundry の Private Endpoint への経路も確認する |
   | 管理 VM の `rt-<stem>-management` | 管理接続、認証、監視、OS 更新と、SQL・Key Vault・監査Blobへのプライベート接続を確認する |

3. 外向き接続を新規に確立し、ハブ Firewall のログで想定した送信元と宛先を確認します。APIM のネットワーク状態と公開 Gateway の API 実行を確認します。失敗した場合は `default-egress` の次ホップを切替前の値に戻します。

このケースの変更対象は APIM と管理 VM の外向き経路です。App Gateway から監査中継・Portal の内部 VIP に向かう `/32` ルートと、Portal の `agw-return` は、基盤 Firewall での TLS 検査を維持するため残します。Portal・Broker・本文監査・公開 TLS Job の ACA と、一時Linuxワーカーを配置する`build`は基盤 Firewall を引き続き使用します。Firewall CA Job は専用 NAT Gateway から外へ出ます。Foundry サービス側の外向き通信は、この変更の影響範囲外です。 [業務経路と監査](../reference/audit/gateway-payload-audit-design.md#通信経路) · [App Gateway v2 の UDR 要件](https://learn.microsoft.com/azure/application-gateway/configuration-infrastructure#supported-user-defined-routes)

## 2. ハブの Resolver を利用する

### Azure 提供 DNS のまま、必要なドメインをハブで解決する

1. ハブ側の Azure DNS Private Resolver で、社内ドメインは企業 DNS、ハブ管理の Azure Private DNS ゾーンはそのゾーンを参照できるハブの inbound endpoint へ転送するようルールを用意します。対象ドメインと転送先ごとに、再帰問い合わせがループしないことを確認します。
2. DNS 転送ルールセットをスポーク VNet へリンクします。ルールセットの VNet リンクは同一リージョン・同一テナント内です。ハブの inbound endpoint 自身を宛先にするルールセットは、その inbound endpoint のハブ VNet へのリンクでループを起こすため、スポーク側にだけ適用します。
3. スポークから社内名、パブリック名、既存の Private Endpoint と内部入口名を新規に問い合わせます。ハブ経由で解決するドメインとその想定応答を確認します。問題があれば、今回追加したスポーク側ルールセットリンク、または今回追加したルールを戻します。 [転送ルールセットによる名前解決](https://learn.microsoft.com/azure/dns/private-resolver-architecture) · [ルールセットの制約](https://learn.microsoft.com/azure/dns/private-resolver-endpoints-rulesets#ruleset-links)

既存のローカル Private DNS ゾーンを使い続ける場合は、スポークのゾーンリンクを保ちます。ハブ側にもその名前の解決が必要なら、ハブから参照できるようゾーンリンクまたは解決経路を用意します。同名の共有ゾーンが既にある場合は [ゾーンの集約](#3-private-dns-ゾーンを集約する) の手順でレコードの管理範囲を照合します。

### VNet の DNS サーバーを中央の IP に変更する

企業方針で VNet の DNS サーバーそのものを指定する場合に実施します。切替先の Resolver に直接問い合わせ、下の表にある名前と Azure の基盤依存先・外部バックエンドのパブリック名が期待どおりに解決されることを確認します。Resolver から参照できるゾーンは配置先 VNet のリンクや転送設定に従うため、スポークにだけリンクしているゾーンも個別に確認します。複数の DNS サーバーを指定する場合は、それぞれで期待する応答が返ることを確認します。 [App Gateway の DNS 設定](https://learn.microsoft.com/azure/application-gateway/configuration-infrastructure#dns-servers-for-name-resolution)

| 名前 | 期待する応答 |
| --- | --- |
| APIM の専用 Gateway FQDN、監査中継・Portal・Broker の内部 FQDN | それぞれの内部 VIP |
| Key Vault、Foundry の Cognitive Services／OpenAI／Foundry Services、Document Intelligence | 対象リソースの Private Endpoint の IP |
| SQL、ACR のログイン用／リージョンデータ用、Event Hubs、監査と証明書状態の Blob | 対象リソースの Private Endpoint の IP |
| Gateway・Portal の公開名、Entra、Azure 管理 API、ACME、外部バックエンド | 現行の公開経路で必要な DNS 応答 |

#### Firewall Policy の上流 DNS を確認する

スポークの利用元が使う DNS は **VNet → DNS サーバー**、Firewall が FQDN を解決する上流 DNS と転送を受け付ける DNS Proxy は **Firewall Policy → DNS 設定**でそれぞれ管理します。標準資材では基盤 Firewall の上流に Azure 提供 DNS を使い、DNS Proxy を有効にしています。基盤 Firewall は監査中継や Portal の内部 FQDN を、ハブ Firewall は集約出口の宛先を、期待する IP に解決できることを確認します。 [Firewall の標準設定](../../infra/modules/network/network.bicep) · [Azure Firewall の DNS 設定](https://learn.microsoft.com/azure/firewall/dns-settings#dns-servers)

| Firewall から必要な DNS 応答 | Firewall Policy の設定 |
| --- | --- |
| 現在の上流で、Firewall が使う名前が期待する IP に解決される | 現在の上流と DNS Proxy 設定を維持する |
| 中央 Resolver でのみ解決できる名前や、中央で異なる応答を返す名前を Firewall も利用する | 通過する Firewall の Policy で **DNS サーバー → カスタム**を選び、承認済みの中央 Resolver を指定する。基盤 Firewall の DNS Proxy は有効のままにする |

利用元が中央 Resolver を直接利用する場合は、利用元から Resolver への経路を確認します。FQDN を条件とする**ネットワーク ルール**で Firewall と利用元の応答を揃える場合は、該当の Firewall Policy で DNS Proxy を有効にします。対象の利用元の DNS に Firewall のプライベート IP を指定し、Proxy が中央 Resolver へ転送するようにします。各経路で必要な TCP／UDP `53` と復路を許可し、中央 Resolver から Firewall へ同じ問い合わせを戻すループを防ぎます。 [ネットワーク ルールの FQDN と DNS Proxy](https://learn.microsoft.com/azure/firewall/fqdn-filtering-network-rules) · [Firewall DNS Proxy の設定](https://learn.microsoft.com/azure/firewall/dns-settings#dns-proxy-configuration)

#### スポークの DNS を切り替える

本資材の ACA は Workload profiles 環境で `Consumption` プロファイルを使います。Workload profiles 環境は DNS 設定を 5 分ごとに自動更新します。従来の Consumption-only は別の環境種別です。ACA の基盤に必要な `AzurePlatformDNS` 宛ての通信を確保し、中央 Resolver からは Azure のプライベート名を解決できる転送経路を用意します。 [ACA の DNS 設定更新](https://learn.microsoft.com/azure/spring-apps/migration/migrate-to-azure-container-apps-network#change-dns-settings) · [ACA のカスタム DNS 要件](https://learn.microsoft.com/azure/container-apps/private-endpoints-with-dns#custom-dns)

1. 切替前の VNet の DNS サーバー、各 Firewall Policy の上流 DNS と DNS Proxy の設定を控え、切戻し用の DNS 経路を維持します。保守時間内に必要な Firewall Policy の変更を先に反映します。DNS Proxy を利用する場合は、Firewall のプライベート IP に問い合わせ、想定した応答を確認してから進みます。DNS Proxy のキャッシュにより、成功応答は最長 1 時間、失敗応答は最長 30 分残ることがあります。 [Firewall DNS Proxy のキャッシュ](https://learn.microsoft.com/azure/firewall/dns-settings#dns-proxy)
2. Azure ポータルのスポーク VNet で **DNS サーバー**を開き、準備した中央 Resolver または Firewall のプライベート IP を指定して保存します。 [VNet の DNS サーバー設定](https://learn.microsoft.com/azure/virtual-network/manage-virtual-network#change-dns-servers-of-a-virtual-network-using-the-azure-portal)
3. 内部サービスに新しい DNS 設定を反映し、名前解決と接続を確認します。
   - **ACA** は DNS の自動更新を待ちます。VNet で設定を保存した後も、レプリカや新規 Job が以前の DNS を使う時間があります。切替前から稼働している Portal・Broker・監査中継のレプリカで、中央 Resolver で解決する名前と Private Endpoint・公開名の応答を確認します。利用できる場合は Resolver のログとも照合します。経過時間だけで合否を決めず、期待する応答が続くことを確認してから進みます。
   - **APIM classic** は **ネットワーク → ネットワーク構成の適用**を実行し、ネットワーク状態とバックエンドの疎通を確認します。Developer SKU は適用中の停止を見込みます。 [APIM の構成反映](https://learn.microsoft.com/azure/api-management/virtual-network-injection-resources#dns) · [APIM Developer の更新時の挙動](https://learn.microsoft.com/azure/api-management/api-management-using-with-internal-vnet)
   - **管理 VM** は再起動して接続を確認します。NIC に固有の DNS 設定がある場合は、そちらも照合します。
4. APIM と ACA の内部バックエンドが正常になったことを確認し、App Gateway v2 を **停止 → 開始** します。停止中は公開 Gateway・Portal にアクセスできません。起動後、バックエンドの正常性、基盤 Firewall を経由する通信、公開 Gateway API と Portal の新規接続を確認します。 [App Gateway の DNS 設定](https://learn.microsoft.com/azure/application-gateway/configuration-infrastructure#dns-servers-for-name-resolution)
5. ACA の DNS 反映を確認した後に開始した Job のログと実行結果を確認します。切替時に進行中だった実行や、反映前に開始した実行は区別します。公開 TLS と Firewall CA の Job は、反映確認後の定期実行で依存先へ接続できたことを確かめます。

ACA の切替を単体で確かめる場合は、隔離した VNet に同じワークロードプロファイルの ACA と検証用 Resolver を用意します。切替前は、Resolver を直接指定した問い合わせで専用名が解決でき、通常の問い合わせでは専用名が解決せずにパブリック名は解決できることを確認します。VNet の DNS 切替後は通常の問い合わせで専用名を解決でき、切戻し後は元の応答へ戻ることを、既存レプリカと各段階で新規起動した Job で確認します。問い合わせ名を毎回変えてキャッシュの影響を避けます。自動更新を待っても反映しない場合にリビジョン再起動を試すときは、再起動前後のレプリカと結果を分けて記録します。 [ACA のリビジョン再起動](https://learn.microsoft.com/azure/container-apps/revisions-manage#revision-restart)

切替後に期待する応答が確認できない場合は、切替前の Resolver へ到達できることを確認し、必要な Firewall Policy の上流 DNS・DNS Proxy を元に戻してから VNet の DNS サーバーを戻します。ACA の元の応答が復旧したことを確認し、APIM のネットワーク構成の適用、管理 VM の再起動、App Gateway の停止・開始を上と同じ順序で反映します。各バックエンドと公開 Gateway・Portal、復旧確認後に開始した Job の疎通が戻ったことを確認します。直接変更で要件を満たせない場合は、転送ルールセット方式が使えるかを確認します。

## 3. Private DNS ゾーンを集約する

1. ローカルと中央のゾーンを名前とリソース ID で対応付けます。Private Endpoint ごとの DNS ゾーングループ、公開名から Private Endpoint までの解決、手動で管理している APIM 内部 Gateway と ACA 内部入口のレコードを棚卸しします。両ゾーンに同じ名前のレコードがある場合は、用途・所有者・既存の参照先を照合します。中央の既存レコードを共有する必要があり、同じ名前で異なる IP を利用者ごとに返す必要がある場合は、DNS の分離方式を先に決めます。
2. 中央のゾーンを参照する VNet と、スポークで採用する解決方式を決めます。ハブの Resolver 経由で引く場合は、先に Resolver 側の VNet を中央ゾーンへリンクします。APIM は内部 Gateway の完全な FQDN をゾーン名とする `@` の A レコード、ACA は環境ごとの既定ドメインにある `*` の A レコードを、現在の内部 VIP と照合して用意します。企業 DNS から転送する場合は、Azure サービスの推奨パブリック DNS サフィックスを Azure 側の inbound endpoint に転送します。 [APIM 内部モードの DNS](https://learn.microsoft.com/azure/api-management/api-management-using-with-internal-vnet#dns-configuration-for-internal-virtual-network-scenarios) · [PE の DNS 統合](https://learn.microsoft.com/azure/private-link/private-endpoint-dns-integration)
3. 保守時間内に、既存 Private Endpoint の **DNS 構成**で DNS ゾーングループが参照するゾーンを中央のリソース ID に切り替えます。複数ゾーンを持つグループは必要な構成をすべて含め、所属先だけを更新します。ゾーングループの構成は Azure Resource Manager でも編集できます。中央に作成されたレコードと対象 PE の全 IP を照合します。切替中にローカル側の自動登録が消える場合があるため、ゾーングループと下のリンク変更を同じ保守枠で行います。 [DNS ゾーングループの仕様](https://learn.microsoft.com/azure/private-link/private-endpoint-dns-integration#private-dns-zone-group) · [DNS ゾーングループの更新 API](https://learn.microsoft.com/rest/api/virtualnetwork/private-dns-zone-groups/create-or-update?view=rest-virtualnetwork-2025-03-01)
4. Azure 提供 DNS から中央のゾーンを直接引く方式では、同名のローカルゾーンのスポークリンクを外して中央ゾーンにリンクします。ハブ Resolver 経由で引く方式では、ローカルリンクを外して、中央へ送る転送経路で問い合わせます。ローカルの同名ゾーンがリンクされたままだと中央への転送よりゾーンの応答が優先されます。ハブ・スポーク・必要なオンプレミス利用元から、新規問い合わせで応答を照合します。 [Azure DNS の名前解決順序](https://learn.microsoft.com/azure/dns/dns-private-resolver-overview#how-azure-dns-private-resolver-works)
5. PE の自動管理範囲と手動レコードの担当を記録します。切戻す場合は、元のローカルゾーンへのグループ参照と自動レコード、手動レコード、元の VNet リンクを復旧し、従来の利用元から応答を読み戻します。

ゾーングループは、構成変更や PE 削除で紐づくレコードを削除することがあります。共有ゾーンの変更や切戻しは今回のリンク、ゾーングループ、対象レコードに絞り、他システムの既存レコードを含むゾーン全体の削除や復元は避けます。公開 Gateway と Portal の公開 DNS は従来どおり App Gateway へ向けます。 [Private Endpoint のハブ＆スポーク DNS](https://learn.microsoft.com/azure/private-link/private-endpoint-dns-integration#peered-virtual-network-workloads)

## 4. ExpressRoute／VPN からの経路伝搬を制御する

1. オンプレミスとの通信にハブのゲートウェイを使う場合は、ピアリングのハブ側で **ゲートウェイ転送を許可**、スポーク側で **リモート ゲートウェイを使用**を構成できるか確認します。ハブに ExpressRoute が存在する場合も、スポークがゲートウェイを共有するかは別途決めます。 [ゲートウェイ共有とピアリング](https://learn.microsoft.com/azure/virtual-network/virtual-network-peering-overview#gateways-and-on-premises-connectivity)
2. ハブ側でスポークへ伝搬される経路を確認します。既に共有している場合はスポークの実効ルートも照合します。標準では APIM・管理 VM・App Gateway のテーブルで BGP 伝搬が有効、各 ACA のテーブルでは無効です。学習経路が App Gateway の Internet 出口や意図した Firewall 経路と干渉する場合、影響を受けるスポークのルートテーブルを選びます。
3. 伝搬を無効にすると、そのテーブルに対する学習済みの経路すべてが対象になります。社内宛・中央 DNS 宛の経路と復路を先に準備します。明示的な UDR が必要なら、到達可能なハブ Firewall／NVA を次ホップにします。ExpressRoute ゲートウェイは UDR の次ホップに指定できないため、利用が必要な経路は BGP を使うか、企業ハブ側の中継を設計します。
4. Azure ポータルで対象のスポークのルートテーブルを開き、**構成 → ゲートウェイ ルートを伝達する**を **いいえ** にします。`AzureFirewallSubnet` も下記に従って確認します。経路を準備したら、必要な場合は両側のピアリングでゲートウェイ共有を有効にします。App Gateway v2 の既定経路、APIM の管理通信、Resolver と管理接続の経路を新規接続で照合します。切替後の往復経路が合わない場合は、今回変更した共有設定、当該テーブルの伝搬設定と UDR を変更前へ戻します。 [Azure のルート選択と BGP 伝搬](https://learn.microsoft.com/azure/virtual-network/virtual-networks-udr-overview#border-gateway-protocol-bgp) · [App Gateway v2 の既定経路](https://learn.microsoft.com/azure/application-gateway/configuration-infrastructure#supported-user-defined-routes)

基盤 Firewall が載る `AzureFirewallSubnet` には標準でルートテーブルがありません。ゲートウェイ共有でこのサブネットにも BGP の既定経路が伝搬される場合は、Firewall の Internet 直接経路を確認します。必要なら `AzureFirewallSubnet` 用テーブルに Internet を次ホップとする `0.0.0.0/0` の UDR を設定します。変更するのはスポーク側のテーブルです。ハブの `GatewaySubnet` の BGP 伝搬は有効のままにします。 [Azure Firewall が学習する既定経路](https://learn.microsoft.com/azure/firewall/firewall-faq#is-forced-tunnelingchaining-to-a-network-virtual-appliance-supported) · [GatewaySubnet の経路要件](https://learn.microsoft.com/azure/virtual-network/virtual-networks-udr-overview#border-gateway-protocol-bgp)

## 変更後の受入と保守

- 公開 TLS と公開 DNS を確認し、外部から新しいセッションで Gateway API を実行し、Portal のヘルスとサインインを確認します。App Gateway の各バックエンド正常性、基盤 Firewall の TLS 検査、監査中継から APIM と Event Hubs への通信、Capture と監査データの到着を照合します。APIM 内部 VIP に対する未許可元からの直接 HTTPS も確認します。 [初回構築の受入項目](../setup/12-verify-deployment.md) · [通信検証](../testing/network-security-validation.md)
- 管理 VM から ACR と SQL、APIM から各バックエンドと専用 Key Vault、Broker の本人接続、公開 TLS と Firewall CA の各 Job の名前解決・実行結果を確認します。切替時の確認結果、担当、変更した設定、戻す値と戻し方を記録します。
- 次の基盤再配備・撤去を計画する際は、先に企業側の変更を確認します。現行 `azd up` の標準検査では、VNet と Firewall Policy のカスタム DNS や、追加した NSG ルールで配備が止まることがあります。また、基盤再配備は `default-egress` や DNS ゾーングループを資材の定義で設定します。企業側の値を先に保全し、保守時間内に標準構成への切戻し、必要な再配備、企業設定の再適用と受入を計画します。APIM の外向き通信を集約した環境では、後から Gateway に API や外部バックエンドを加える際の宛先許可も、ハブ Firewall の担当者と更新します。 [基盤の更新手順](../operations/deployment.md#同じ環境を更新する) · [Firewall Policy の設計](../reference/architecture/firewall-policy-design.md)
