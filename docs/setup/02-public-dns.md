# 02. 公開DNSとACME検証専用ゾーンを準備する

前：[01. 事前準備](01-prerequisites.md) · [README](../../README.md) · 次：[03. DNS用マネージドIDの準備](03-dns-identity.md)

Gateway・Portalの公開名を管理するゾーンと、証明書のDNS-01検証専用のAzure Public DNSゾーンを同じDNS用Subscriptionに用意します。構築前にDNS担当者が両ゾーンのNS委任と、公開側のチャレンジ用CNAME 2件を設定します。公開TLS Jobには検証専用ゾーンでTXTを操作する権限を付与します。

公開ゾーン、検証専用ゾーン、DNS用ID、DNS側のロール割り当ては構築前の外部資源です。DNS担当者が保持方針を確認します。これらは基盤の`azd down`で削除されません。

## 1. 公開名と検証名を決める

[第01章](01-prerequisites.md)で決めたGateway・Portalの公開FQDNを使います。表と `dig` の出力例には `example.com`、ポータル画面には撮影用の `egakumi.com` を使っています。実際のゾーン名・FQDNは環境別の保護記録へ控えます。

| 用途 | 公開名の例 | 証明書検証用CNAMEの所有者名の例 | 検証専用ゾーンにあるCNAMEの宛先の例 |
| --- | --- | --- | --- |
| Gateway | `gateway.example.com` | `_acme-challenge.gateway.example.com` | `gateway.acme-validation.example.com` |
| Portal | `portal.example.com` | `_acme-challenge.portal.example.com` | `portal.acme-validation.example.com` |

この例では公開ゾーンが `example.com`、検証専用ゾーンが `acme-validation.example.com` です。検証先には専用ゾーン直下の別々の名前を使い、ゾーン頂点、子ゾーンに委任された名前、別のCNAMEを指す名前は避けます。証明書のSANはGateway・Portalの公開名2件から生成します。検証専用ゾーンを環境ごとに分けると、UAMIが操作できるTXTをその環境に限定できます。

## 2. 両ゾーンのNSを委任する

### 公開ゾーンを用意する

Azureポータルで **DNS ゾーン** を検索し、**パブリック DNS ゾーン**を開きます。既存の公開ゾーンを使う場合は、一覧から対象を開いてゾーン名・DNS用Subscription・リソースグループ（RG）を照合し、概要のネームサーバー確認へ進みます。

1. 新規作成する場合は、一覧で **作成** を選びます。**基本** でDNS用SubscriptionとRGを指定します。専用のRGを用意する場合は、**新規作成** から名前と場所を設定します。
2. ドメインの親ゾーンを作成する場合は、**このゾーンは、既に Azure DNS でホストされている既存のゾーンの子です** のチェックを外し、**名前** に公開ゾーン名を入力します。

   ![Azureポータルで公開DNSゾーンの作成先とゾーン名を設定](../images/02-public-dns/01-parent-zone-create.png)

3. **確認および作成** で内容を照合し、**作成** を選びます。デプロイ完了後、**リソースに移動** で公開ゾーンを開きます。
4. 公開ゾーンの **概要** でAzureが割り当てたネームサーバーを控えます。上位ゾーンの委任が必要な場合は、ドメイン登録事業者または上位ゾーンの管理画面で、公開ゾーンのNSを登録します。既存の委任がある場合は、その値をAzureの割当NSと照合します。

   ![公開ゾーンの概要で割当ネームサーバーと子ゾーンの作成ボタンを確認](../images/02-public-dns/02-parent-zone-overview.png)

### ACME検証専用ゾーンを用意する

1. 検証専用ゾーンを公開ゾーンの子として新規作成する場合は、公開ゾーンの **概要** で **子ゾーン** を選びます。公開ゾーンと同じDNS用Subscriptionを指定し、RGを選びます。親ゾーンを照合し、**名前** に子ゾーンの部分だけを入力します。例では `acme-validation` です。

   ![公開ゾーンを親に指定した子ゾーン作成フォーム](../images/02-public-dns/03-validation-zone-create.png)

2. **確認および作成** で内容を照合し、**作成** を選びます。この画面から作成すると、親ゾーンのレコードセットに子ゾーンへのNS委任が追加されます。検証専用ゾーンの **概要** でAzureの割当NSを控え、親ゾーンのNSレコードがその値と一致することを確認します。既存ゾーンや別の親配下の検証専用ゾーンを使う場合は、委任先を照合し、必要に応じてその親ゾーンでNSを登録します。

   ![検証専用ゾーンの概要で割当ネームサーバーを確認](../images/02-public-dns/04-validation-zone-overview.png)

3. 両ゾーンの権威NSを外部から照会し、Azureの割当NSと照合します。検証専用ゾーンの **概要** でSubscription IDを確認し、**JSON ビュー** から完全なリソースIDを控えます。

[Azureの公開DNSゾーンの作成](https://learn.microsoft.com/en-us/azure/dns/dns-getstarted-portal) · [子ゾーンの作成](https://learn.microsoft.com/en-us/azure/dns/tutorial-public-dns-zones-child) · [ドメインの委任](https://learn.microsoft.com/en-us/azure/dns/dns-delegate-domain-azure-dns)

## 3. 公開ゾーンに検証用CNAMEを登録する

1. 公開ゾーンの **レコードセット** を開き、Gateway・Portalそれぞれの `_acme-challenge.<公開FQDN>` と同じ所有者名に既存レコードがあるか確認します。予定の宛先を指すCNAMEは維持します。TXTなどがCNAMEと競合する場合は、DNS担当者が利用中の検証と所有者を確認し、置き換えを調整します。Entraのドメイン確認に使用中のTXTは既存の運用に従います。
2. 未登録のCNAMEをGateway用とPortal用で1件ずつ登録します。各レコードで **追加** を選び、**名前** に所有者名からゾーン名を除いた部分を入力します。**種類** を **CNAME**、**エイリアスのレコード セット** を **いいえ** に設定し、**エイリアス** に第1節の対応する宛先を入力して保存します。

   ![GatewayのCNAMEを追加するフォームで名前・種類・宛先を設定](../images/02-public-dns/05-gateway-cname-create.png)

   図はGateway用の `_acme-challenge.gateway` の入力例です。Portal用も **追加** から同じ操作を行い、**名前** に `_acme-challenge.portal`、**エイリアス** にPortal用の宛先（本文の例では `portal.acme-validation.example.com`）を入力します。

3. 公開ゾーンのレコードセット一覧で、CNAME 2件の名前・種類・値を照合します。検証専用ゾーンが公開ゾーンの子なら、同じ一覧で子ゾーンの委任NSも確認します。

   ![公開ゾーンのレコードセット一覧で子ゾーンのNSとCNAMEの宛先を確認](../images/02-public-dns/06-parent-recordsets.png)

4. 公開ゾーンの権威NSと外部の再帰DNSからCNAME 2件を照会し、それぞれの宛先が予定したFQDNであることを確認します。検証専用ゾーンのTXTは、証明書の発行・更新が必要になったときに公開TLS Jobが作成します。

### `dig` の出力例と判定

実際の照会では、`example.com` 以下の名前とネームサーバーを作業対象の値に置き換えます。以下は、端末が外部の再帰DNSを使っている場合の架空の出力例です。別のリゾルバーを指定する場合は、組織で利用が認められた外部の再帰DNSを `@<サーバー名またはIPアドレス>` で指定します。`$` に続く行が実行するコマンドです。

```console
$ dig +short NS example.com
ns1-xx.azure-dns.com.
ns2-xx.azure-dns.net.
ns3-xx.azure-dns.org.
ns4-xx.azure-dns.info.

$ dig +short NS acme-validation.example.com
ns1-yy.azure-dns.com.
ns2-yy.azure-dns.net.
ns3-yy.azure-dns.org.
ns4-yy.azure-dns.info.

$ dig +short CNAME _acme-challenge.gateway.example.com
gateway.acme-validation.example.com.

$ dig +short CNAME _acme-challenge.portal.example.com
portal.acme-validation.example.com.
```

両ゾーンのNSは、表示順に関係なく、各ゾーンの **概要** に表示された割当NSの集合と一致すればOKです。CNAMEは、Gateway・Portalそれぞれに第1節で決めた宛先が1件ずつ返ればOKです。出力末尾のドットはDNSルートを表します。空欄や異なる値が返る場合は、委任やレコード設定、DNSキャッシュによる反映待ちを確認します。

権威NSへの直接照会では、公開ゾーンの割当NSの1つを `@` の直後に指定します。`status: NOERROR` と `aa`（権威応答）があり、`ANSWER SECTION` のCNAMEが予定の宛先と一致することを確認します。Portalもこの方法で照会します。

```console
$ dig @ns1-xx.azure-dns.com. +norecurse +noall +comments +answer CNAME _acme-challenge.gateway.example.com
;; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 12345
;; flags: qr aa; QUERY: 1, ANSWER: 1, AUTHORITY: 0, ADDITIONAL: 1

;; ANSWER SECTION:
_acme-challenge.gateway.example.com. 3600 IN CNAME gateway.acme-validation.example.com.
```

[DNS-01でのCNAME委任](https://github.com/letsencrypt/website/blob/main/content/en/docs/challenge-types.md#dns-01-challenge) · [Posh-ACMEのDNSチャレンジエイリアス](https://github.com/rmbolger/Posh-ACME/blob/main/docs/Guides/Using-DNS-Challenge-Aliases.md)

## 4. 基盤構築へ引き継ぐ

[第03章](03-dns-identity.md)で、公開TLS Job用のUAMIに検証専用ゾーンのTXT操作権限を付与します。[第05章](05-build-infra.md)の構築実行者には、DNS用Subscriptionのゾーン一覧と、公開ゾーン・検証専用ゾーンのCNAMEを読み取る権限が必要です。構築後の公開ゾーンでは、Aエイリアスの読取と書き込み権限も使います。

| 控える値 | [第04章の保護params](04-params.md)の設定先 |
| --- | --- |
| 両ゾーンが属するDNS用Subscription ID | `certificate.azureDnsSubscriptionId` |
| 検証専用ゾーンの完全なリソースID | `certificate.azureDnsValidationZoneResourceId` |
| Gateway用CNAMEの宛先FQDN | `certificate.azureDnsChallengeAliases.gateway` |
| Portal用CNAMEの宛先FQDN | `certificate.azureDnsChallengeAliases.portal` |
| 第03章で準備したUAMIの完全なリソースID | `certificate.azureDnsManagedIdentityResourceId` |

外部照会の結果と、CNAME 2件・検証専用ゾーンの情報を保護記録に保存します。入力値とAzure側の参照を[第05章](05-build-infra.md)の構築時に照合します。

## 5. 構築後のDNSと証明書を確認する

| レコード | 設定する主体と時期 |
| --- | --- |
| 両ゾーンのNS、公開ゾーンのチャレンジCNAME | DNS担当者が構築前に設定し、定期更新に備えて維持 |
| 検証専用ゾーンの検証TXT | 公開TLS JobがDNS-01の取得・更新時に作成し、該当検証値を回収 |
| Gateway・PortalのAエイリアス | App GatewayのPublic IP作成と証明書の配信確認後に、基盤構築の`postprovision`が公開ゾーンで設定 |

ACME認証の再利用で新しいTXTが作成されない場合があります。失敗後に残ったTXTは、DNS担当者が該当の証明書注文と照合します。

`postprovision`は公開名に最も長く一致するAzure DNSゾーンを使い、既存のTTL・メタデータを保持します。別のサービスを参照するレコードや同じ公開名のCNAMEと競合した場合は停止します。結果は `.local/<environment>/state/public-dns.json` に保存されます。

構築後はGateway・Portalの公開名、証明書のSANと期限、公開TLS Jobの結果を確認します。標準設定では12時間ごとに確認し、有効期限30日前から更新を試みます。公開TLS JobへのIDの割り当て、TXT権限、公開側のCNAMEと委任先のNSを維持します。 [初回構築の受入](16-verify-deployment.md) · [公開TLS証明書のJob](../operations/certificate-jobs.md)
