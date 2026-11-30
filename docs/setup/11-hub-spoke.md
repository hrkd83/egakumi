# 11. ハブ＆スポーク接続（任意）

前：[10. egakumi-portalを新規登録](10-egakumi-portal.md) · [README](../../README.md) · 次：[12. Gatewayの個別配備](12-deploy-gateway.md)

企業ハブを使う環境では、[基盤](08-build-infra.md)の構築後、GatewayとPortalの個別配備前にハブへ接続します。この順にすると、イメージ作成と非公開ACRへの登録、SQL初期化、APIへの接続を実際に使う経路で検証できます。独立VNetを使う環境は[第12章](12-deploy-gateway.md)へ進みます。

企業ポリシーで初回から中央DNS・集約出口・ハブ接続が必須の場合は、`azd up`の前にネットワーク担当者と配備方法を決めます。基盤自身も証明書の初回発行にAzure DNS・ACMEへの経路と非公開ACR・Key Vaultへの到達性を必要とします。ハブのFirewall・DNS・ExpressRoute／VPN・変更権限は企業ごとに異なるため、許可する通信と切戻しの順序を確認します。 [Azureのハブ＆スポークの設計](https://learn.microsoft.com/azure/architecture/networking/architecture/hub-spoke)

## 最初に決めること

| 確認 | 決めるもの |
| --- | --- |
| 接続 | ハブVNet、CIDR重複の回避、双方向ピアリング・復路の担当。ハブFW等が転送する場合は必要な方向の転送トラフィック許可を確認 |
| 出口 | ローカルFWを維持するか、APIM・管理VMの外向けを集約FWへ送るか |
| DNS | Azure提供DNSを維持するか、中央DNS／Resolverへ問い合わせるか |
| Private DNS | ローカルゾーンを維持するか、中央管理ゾーンへ統合するか |
| 経路伝搬 | ExpressRoute／VPNのゲートウェイを共有する場合のピアリング設定と、経路伝搬を止めた場合に必要な社内・DNS宛経路 |

基盤にはAppGW・PE・Firewall・APIM・管理VMに加え、Portal、Broker、証明書Job、本文監査の4つのACA用サブネットがあります。各区画のCIDRは`network.subnetPrefixes`と基盤の配備出力で照合します。PEと`AzureFirewallSubnet`を除く各サブネットには専用のルートテーブルがあります。`network.bgpRoutePropagation`で伝搬を選択できるのは`agw`・`apim`・`management`で、既定は許可です。4つのACA用ルートテーブルは伝搬を無効にします。

## 業務経路と出口を確認する

業務APIは **AppGW → 基盤Firewall → 監査用ACAの中継 → APIM → 接続先**、Portalは **AppGW → 基盤Firewall → Portal用ACA** を通ります。AppGWから各ACAへのHTTPSを基盤FirewallのApplication RuleでTLS検査し、監査中継からAPIMの内部VIPへはVNet内の直接HTTPSで接続します。中継は本文のコピーをEvent HubsのPrivate Endpointへ送信し、Event Hubs Captureが監査Storageへ保存します。 [本文監査の通信経路](../reference/audit/gateway-payload-audit-design.md#通信経路)

| 対象 | 変更・維持する内容 |
| --- | --- |
| APIM用 `rt-<environment>-<product>-apim` | 集約出口を使う場合、`default-egress`の`0.0.0.0/0`を承認済みハブFWのprivate IPへ変更。監査中継とのVNet内の経路と、製品の管理用`apim-management-direct`（`ApiManagement`宛の`Internet`）を維持。外部ツール・Entra・サービス依存先への許可を集約側で確保 |
| 管理VM用 `rt-<environment>-<product>-vm` | 必要なら`default-egress`を集約出口へ変更。認証・監視・OS更新・非公開ACR・管理接続の許可を先に準備 |
| ACA用 `rt-<environment>-<product>-<portal / broker / certificate / audit>` | `default-egress`は基盤Firewall。Portal用の`agw-return`を維持。監査中継からAPIMとEvent Hubs PE、各ACAから用途別のPrivate Endpoint、証明書JobからDNS管理APIとACMEへの経路を確認 |
| AppGW用 `rt-<environment>-<product>-agw` | 監査中継とPortalの内部VIP `/32` 宛の `audit-via-firewall` と `portal-via-firewall` を基盤Firewall向けに維持。AppGW v2の管理通信にはInternet向けの既定経路を確保 |
| PEサブネット | Private EndpointへのVNet内の経路と、割り当てられたPEの全IPに対するNSGの許可を照合 |
| `AzureFirewallSubnet` | 標準資材では利用者NSGと専用RTの関連付けはなし。APIM・管理VMの集約出口とは独立して、基盤FirewallがAppGWから監査中継とPortalへのHTTPSを検査 |

Foundry本体は基盤VNetのサブネット内にありません。PE側のUDRでマネージド側アウトバウンドまで変更できるとは扱いません。[AppGWのUDR要件](https://learn.microsoft.com/en-us/azure/application-gateway/configuration-infrastructure#supported-user-defined-routes)、[APIM classicの必須通信](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference)

集約FWへの変更でAPIMの外部backend接続元IPが変わる場合は、接続先の許可元も照合します。
監査用・証明書用のルートテーブルは、標準の`default-egress`だけを持つ構成を再開時にも照合します。中央DNSを利用する場合は、これらのルートテーブルに追加経路を作らずに到達できるResolverやフォワーダーを準備します。

## DNSサーバー・ゾーンを変える

VNetの「DNSサーバー」を変更する前に、各利用元から切替先へ問い合わせ、必要な公開名・private名を解決できることを確認します。

| 対象 | 確認する名前と応答 |
| --- | --- |
| APIMとACAの入口 | 専用のAPIM Gateway FQDN、およびPortal・Broker・本文監査用ACAのアプリFQDNが、それぞれの内部VIPに解決 |
| Key Vault・Foundry・Document Intelligence | Key Vault用1ゾーンで業務用・APIM専用・公開TLS用・Graph OBO署名用の各FQDNが自身のPEに解決。Foundryの4アカウントはCognitive Services、OpenAI、Foundry Servicesの3ゾーン、Document IntelligenceはCognitive Servicesのゾーンで確認 |
| SQL・ACR・Event Hubs・Blob | SQLサーバー名、ACRのログイン用とリージョンデータ用の名前、Event Hubsの名前空間名、基盤監査・Foundry監査・証明書状態のBlobサービス名が、それぞれ対象のPEに解決 |

- **ローカルゾーンを維持：** 中央DNSからAzure側Resolver等へ転送し、必要なVNetリンクを準備する。ピアリングだけではPrivate DNSの名前解決は共有されない。
- **中央ゾーンへ統合：** 既存ゾーンのResource ID、PEのDNS zone group、APIM実VIPのレコード、VNetリンクをDNS担当者と対応付ける。PE自動レコードを別IaCで二重管理しない。
- **NSG・FW：** 問い合わせ元から中央DNS IPへのTCP／UDP `53`を許可する。基盤FirewallのDNS Proxyとその上流DNSは、VNetに設定するDNSサーバーとは別に照合する。Firewall自身がTLS検査ルールのバックエンドFQDNを期待する内部VIPへ解決できることを確認する。

公開GatewayとPortalのAレコードは基盤のAppGWへ向けます。中央DNSへの変更後も、採用する外部backendの公開FQDNを解決できることを確認します。

切替後はAPIMのネットワーク構成の適用、AppGWのStop／Start、管理VMのDNS再取得／必要な再起動を保守時間に行います。既存接続の成功に依存せず、新規接続で確認します。[APIMのDNS反映](https://learn.microsoft.com/en-us/azure/api-management/api-management-using-with-vnet#custom-dns-server-setup)、[AppGWのDNS反映](https://learn.microsoft.com/en-us/azure/application-gateway/configuration-infrastructure#dns-servers-for-name-resolution)、[PEのDNS統合](https://learn.microsoft.com/en-us/azure/private-link/private-endpoint-dns-integration)

## ExpressRoute／VPNの伝搬を止める

対象RTの「構成」でゲートウェイのルート伝搬を無効にします。管理中の利用者設定では`network.bgpRoutePropagation`の対象キーを`false`（伝搬しない）にします。Azure ARMの属性名は`disableBgpRoutePropagation`のため、Bicep内部で値を反転して`true`を渡します。利用者設定を`true`（伝搬する）にした場合、ARM属性は`false`です。

既定経路だけを除外する設定ではありません。失われる社内宛・中央DNS宛経路と復路を確認し、必要なUDR等を先に設計します。AppGWへ伝搬されるデフォルトルートにも注意します。[Azureの経路選択・BGP伝搬](https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-udr-overview)

## 実施する順番

1. DNS・全ルート・伝搬・NSG／FW・ゾーン関連付けを保存し、変更対象と切戻し方法を決める。
2. 双方向ピアリング、集約FWの許可・復路、中央DNSの転送・ゾーン参照を先に準備する。
3. 必要なNSG／FW許可を追加してから、DNS・出口・伝搬を対象ごとに変更する。
4. 名前解決と実効ルートを確認する。AppGWから基盤Firewallを経由する監査中継・Portal宛、監査中継からAPIM・Event Hubs宛、APIMからFoundry・Document Intelligence・専用Vault宛、管理VMから非公開ACR・SQL宛、証明書Jobの依存先を照合する。APIM業務用HTTPSへの直通が監査用ACA以外の未許可元から拒否されることを確認する。Gateway・Portalを個別配備した後、実APIと本文の保存を[第14章](14-verify-deployment.md)で確認する。
5. 不合格なら保存した値へ戻し、同じ通信を再確認する。企業共有資源の既存設定は戻し対象に含めない。

変更・反映待ち・保持・追加設備の概算費用を実施前に確認します。

## 基盤の再配備・撤去との関係

企業接続に伴う変更は自動追従しません。基盤を`azd up`または`azd provision`で再配備すると、変更した経路やDNS設定が基盤資材の定義に戻る場合があります。再配備前に差分を確認し、採用した企業設定を管理する方法を決めます。中央ゾーンへ管理範囲を移す場合は、既存ゾーンの所有者と配備方式を合わせて確認します。

`down`は基盤の5RGを対象にします。中央DNS・ハブ側ピアリング・FW許可・Entra・公開DNSは各担当者が処理します。PEのzone group削除が中央レコードへ与える影響も事前確認します。本番の`Locked`監査保管は保持期間中に削除できません。

企業接続は、企業設定・実通信・再配備／撤去の分担を確認して完了とします。

## 完了条件

- 接続先の企業方針に合わせ、変更対象・担当者・切戻し方法を記録した。
- DNS・往復経路・NSG／FWを照合し、変更後の通信を新規接続で確認した。
- 基盤の再配備・撤去で維持する設定と、企業側で管理・撤去する設定を明確にした。

基盤とEntra登録、ハブ接続の確認が完了したら[Gatewayの個別配備](12-deploy-gateway.md)へ進みます。アプリ配備後にネットワークを変更した場合は、公開API・Portal認証・SQL／ACRへの接続を再確認します。 [更新・撤去の手順](../operations/README.md)
