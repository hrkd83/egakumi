# 管理 VM の接続を企業の踏み台へ切り替える

[README](../../README.md) · [管理 VM への本人接続](../operations/management-vm-access.md)

独立 VNet の標準管理経路は、作業端末から Bastion Standard 経由で行う Entra SSH です。会社の専用踏み台を使う場合は、踏み台から管理 VM のプライベート IP への到達性に応じて、接続方法を選びます。

## 踏み台から管理 VM にプライベート接続できる場合

1. 管理 VM のプライベート IP への往復経路と、NSG が実際に受け取る踏み台の送信元 CIDR を確認します。作業用の許可を踏み台の承認済み CIDR から対象 VM の `/32` への TCP 22 に絞り、本人の Entra SSH が成功することを確認します。 [管理 VM への本人接続](../operations/management-vm-access.md#付与と接続)
2. 企業経路で管理 VM へ接続・再接続できることと、通常保守に必要な到達性を確認してから切替を承認します。既存の Bastion セッションを閉じ、作業用の SSH 許可、VM ログイン権限、保守グループへの所属を回収します。
3. `.local/<environment>/state/latest.json` の `outputs.managementBastion` を使い、Bastion 本体、Public IP、NSG、専用サブネットが今回の環境に属することを確認します。Bastion 本体を削除し、関連付けが解除されてから専用の Public IP と `AzureBastionSubnet` を削除します。最後に、Bastion 専用の NSG を削除します。
4. 環境の保護 params の `management.accessMode` を `private` に切り替えます。`network.subnetPrefixes` の `bastion` を削除し、`management.bastionAllowedSourceCidrs` を `[]` に設定して、[第05章](../setup/05-build-infra.md#5-4-azd-upを実行する)の手順で基盤に反映します。企業経路で新規接続を確認し、切替結果と回収記録を保護領域に保存します。

## 踏み台から管理 VM にプライベート接続できない場合

会社の踏み台を Bastion の作業端末として使う場合は、Azure CLI で Azure にサインインでき、Bastion の HTTPS 443 に到達できることを確認します。踏み台の Azure CLI が使う承認済みの公開 IPv4 CIDR を `management.bastionAllowedSourceCidrs` に指定し、第05章の `azd up` で反映します。 [Bastion の公開入口](https://learn.microsoft.com/azure/bastion/bastion-nsg#azurebastionsubnet)

会社の踏み台を Bastion の代替経路にする場合は、企業ハブとのピアリング、VPN、ExpressRoute などで管理 VM までの往路と復路を先に用意します。企業経路でプライベート到達が確認できたら、上の切替手順を実施します。 [構築後のハブ＆スポーク接続](hub-spoke.md) · [VNet ピアリングとオンプレミス接続](https://learn.microsoft.com/azure/virtual-network/virtual-network-peering-overview#gateways-and-on-premises-connectivity)
