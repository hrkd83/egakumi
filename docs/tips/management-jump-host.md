# 管理 VM の接続を企業の踏み台へ切り替える

[README](../../README.md) · [管理 VM への本人接続](../operations/management-vm-access.md)

独立 VNet の標準管理経路は、Azure ポータルから Azure Bastion Basic を経由する Entra RDP です。会社の専用踏み台を使用する場合は、踏み台から Windows 管理 VM のプライベート IP への到達性を確認します。

## 踏み台から管理 VM にプライベート接続できる場合

1. 管理 VM のプライベート IP への往復経路と、NSG が実際に受け取る踏み台の承認済み送信元 CIDR を確認します。
2. 新規構築の保護 params で `management.accessMode` を `private`、`management.rdpSourceCidrs` を踏み台の承認済み CIDR、`management.bastionAllowedSourceCidrs` を `[]` とします。`network.subnetPrefixes` の `bastion` は省略します。基盤を配備したら、管理 VM の実 IP `/32` への TCP 3389 が指定した送信元だけに許可されることを照合します。 [基盤の配備](../setup/05-build-infra.md)
3. 踏み台の Windows で、Entra に登録された VM のホスト名が対象のプライベート IP に解決されることを確認し、`Test-NetConnection -ComputerName '<MANAGEMENT_VM_HOSTNAME>' -Port 3389` で疎通を確認します。
4. [作業用の権限付与](../operations/management-vm-access.md#付与と接続)に沿って本人の VM ログイン権限を作業時間に限定します。リモートデスクトップ接続の詳細設定で「Web アカウントを使用してリモート コンピューターにサインインする」を選び、確認済みのホスト名を入力します。本人の接続、必要な保守、回収後の新規接続の拒否を確認します。 [Windows VM の Entra RDP](https://learn.microsoft.com/entra/identity/devices/howto-vm-sign-in-azure-ad-windows)

## 踏み台から管理 VM にプライベート接続できない場合

会社の踏み台を Bastion の作業端末として使う場合は、踏み台のブラウザーで Azure ポータルにサインインでき、Bastion の HTTPS 443 に到達できることを確認します。ブラウザーから Bastion 宛てに使う承認済みの公開 IPv4 CIDR を `management.bastionAllowedSourceCidrs` に指定し、第05章の `azd up` で反映します。 [Bastion の公開入口](https://learn.microsoft.com/azure/bastion/bastion-nsg#azurebastionsubnet)

会社の踏み台を Bastion の代替経路にする場合は、企業ハブとのピアリング、VPN、ExpressRoute などで管理 VM までの往路と復路を先に用意します。企業経路でプライベート到達を確認してから、前節の手順で配備します。 [構築後のハブ＆スポーク接続](hub-spoke.md) · [VNet ピアリングとオンプレミス接続](https://learn.microsoft.com/azure/virtual-network/virtual-network-peering-overview#gateways-and-on-premises-connectivity)
