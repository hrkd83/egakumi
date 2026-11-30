# 02. 公開DNSとACME検証専用ゾーンを準備する

前：[01. 事前準備](01-prerequisites.md) · [README](../../README.md) · 次：[03. DNS用マネージドIDの準備](03-dns-identity.md)

Gateway・Portalの公開名を管理するゾーンと、証明書のDNS-01検証専用のAzure Public DNSゾーンを同じDNS用Subscriptionに用意します。構築前にDNS担当者が両ゾーンのNS委任と、公開側のチャレンジ用CNAME 2件を設定します。公開TLS Jobには検証専用ゾーンでTXTを操作する権限を付与します。

公開ゾーン、検証専用ゾーン、DNS用ID、DNS側のロール割り当ては構築前の外部資源です。DNS担当者が保持方針を確認します。これらは基盤の`azd down`で削除されません。

## 1. 公開名と検証名を決める

[第01章](01-prerequisites.md)で決めたGateway・Portalの公開FQDNを使います。次の例は架空の値で、実際のゾーン名・FQDNは環境別の保護記録へ控えます。

| 用途 | 公開名の例 | 証明書検証用CNAMEの所有者名の例 | 検証専用ゾーンにあるCNAMEの宛先の例 |
| --- | --- | --- | --- |
| Gateway | `gateway.example.com` | `_acme-challenge.gateway.example.com` | `gateway.acme-validation.example.com` |
| Portal | `portal.example.com` | `_acme-challenge.portal.example.com` | `portal.acme-validation.example.com` |

この例では公開ゾーンが `example.com`、検証専用ゾーンが `acme-validation.example.com` です。検証先には専用ゾーン直下の別々の名前を使い、ゾーン頂点、子ゾーンに委任された名前、別のCNAMEを指す名前は避けます。証明書のSANはGateway・Portalの公開名2件から生成します。検証専用ゾーンを環境ごとに分けると、UAMIが操作できるTXTをその環境に限定できます。

## 2. 両ゾーンのNSを委任する

1. Azure Portalで**DNSゾーン**を開き、Gateway・Portalの公開レコードを置くゾーンと、検証専用ゾーンを同じDNS用Subscriptionに用意します。既存の公開ゾーンを使う場合は名前、Subscription、リソースグループ（RG）を照合します。
2. 各公開DNSゾーンにAzureが割り当てたネームサーバーを控えます。ドメイン登録事業者または親ゾーンの管理画面で、子ゾーン名に対応するNSレコードを登録します。検証専用ゾーンを公開ゾーンの子にした場合は、公開ゾーンにその委任を登録します。
3. 両ゾーンの権威NSを外部から照会し、Azureが割り当てたネームサーバーと照合します。検証専用ゾーンの**プロパティ**から完全なリソースIDとSubscription IDを控えます。

[Azureの公開DNSゾーンの作成](https://learn.microsoft.com/en-us/azure/dns/dns-getstarted-portal) · [ドメインの委任](https://learn.microsoft.com/en-us/azure/dns/dns-delegate-domain-azure-dns)

## 3. 公開ゾーンに検証用CNAMEを登録する

1. 公開DNSゾーンのレコードセットに、Gateway・Portalそれぞれの `_acme-challenge.<公開FQDN>` を所有者名とし、前節で決めた検証名のFQDNを宛先とするCNAMEを作成します。Azure Portalでレコードセット名へ入力するのはゾーン名を除いた部分です。例では `_acme-challenge.gateway` と `_acme-challenge.portal` です。
2. 同じ所有者名にTXTなどの既存レコードがありCNAMEと競合する場合は、DNS担当者が利用中の検証と所有者を確認し、置き換えを調整してから作成します。Entraのドメイン確認に使用中のTXTは既存の運用に従います。
3. 公開ゾーンの権威NSと外部の再帰DNSからCNAME 2件を照会し、それぞれの宛先が予定したFQDNであることを確認します。検証専用ゾーンのTXTは、証明書の発行・更新が必要になったときに公開TLS Jobが作成します。

`dig` で照会する場合の例です。先にNSを確認し、権威NSへの直接照会では各ゾーンに表示されたサーバー名を指定します。

```sh
dig +short NS example.com
dig +short NS acme-validation.example.com
dig +short CNAME _acme-challenge.gateway.example.com
dig +short CNAME _acme-challenge.portal.example.com
```

[DNS-01でのCNAME委任](https://github.com/letsencrypt/website/blob/main/content/en/docs/challenge-types.md#dns-01-challenge) · [Posh-ACMEのDNSチャレンジエイリアス](https://github.com/rmbolger/Posh-ACME/blob/main/docs/Guides/Using-DNS-Challenge-Aliases.md)

## 4. 基盤構築へ引き継ぐ

[第03章](03-dns-identity.md)で、公開TLS Job用のUAMIにゾーン探索の読取権限と、検証専用ゾーンのTXT操作権限を付与します。構築実行者には、DNS用Subscriptionのゾーン一覧と、公開ゾーン・検証専用ゾーンのCNAMEを読み取る権限が必要です。構築後の公開ゾーンでは、Aエイリアスの読取と書き込み権限も使います。

| 控える値 | [第04章の保護params](04-params.md)の設定先 |
| --- | --- |
| 両ゾーンが属するDNS用Subscription ID | `certificate.azureDnsSubscriptionId` |
| 検証専用ゾーンの完全なリソースID | `certificate.azureDnsValidationZoneResourceId` |
| Gateway用CNAMEの宛先FQDN | `certificate.azureDnsChallengeAliases.gateway` |
| Portal用CNAMEの宛先FQDN | `certificate.azureDnsChallengeAliases.portal` |
| 第03章で準備したUAMIの完全なリソースID | `certificate.azureDnsManagedIdentityResourceId` |

外部照会の結果と、CNAME 2件・検証専用ゾーン・各ロールのスコープを保護記録に保存します。入力値とAzure側の参照を[第05章](05-build-infra.md)の構築時に照合します。

## 5. 構築後のDNSと証明書を確認する

| レコード | 設定する主体と時期 |
| --- | --- |
| 両ゾーンのNS、公開ゾーンのチャレンジCNAME | DNS担当者が構築前に設定し、定期更新に備えて維持 |
| 検証専用ゾーンの検証TXT | 公開TLS JobがDNS-01の取得・更新時に作成し、該当検証値を回収 |
| Gateway・PortalのAエイリアス | App GatewayのPublic IP作成と証明書の配信確認後に、基盤構築の`postprovision`が公開ゾーンで設定 |

ACME認証の再利用で新しいTXTが作成されない場合があります。失敗後に残ったTXTは、DNS担当者が該当の証明書注文と照合します。

`postprovision`は公開名に最も長く一致するAzure DNSゾーンを使い、既存のTTL・メタデータを保持します。別のサービスを参照するレコードや同じ公開名のCNAMEと競合した場合は停止します。結果は `.local/<environment>/state/public-dns.json` に保存されます。

構築後はGateway・Portalの公開名、証明書のSANと期限、公開TLS Jobの結果を確認します。標準設定では12時間ごとに確認し、有効期限30日前から更新を試みます。公開TLS JobへのIDの割り当て、TXT権限、公開側のCNAMEと委任先のNSを維持します。 [初回構築の受入](16-verify-deployment.md) · [公開TLS証明書のJob](../operations/certificate-jobs.md)
