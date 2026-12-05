# 管理 VM の接続を企業の踏み台へ切り替える

[README](../../README.md) · [管理 VM への本人接続](../operations/management-vm-access.md)

独立 VNet の標準管理経路は、Azure ポータルから Azure Bastion Basic を経由する Entra SSH です。会社の専用踏み台を使う場合は、踏み台から管理 VM のプライベート IP への到達性に応じて、接続方法を選びます。

## 踏み台から管理 VM にプライベート接続できる場合

1. 管理 VM のプライベート IP への往復経路と、NSG が実際に受け取る踏み台の送信元 CIDR を確認します。管理 VM サブネットの NSG に、作業用の受信許可を追加します。送信元は踏み台の承認済み CIDR、宛先は対象 VM の `/32`、プロトコルと宛先ポートは TCP 22 です。既存規則と重複せず終端拒否より前の優先度を選び、規則名・期限・回収担当を保護記録に控えます。[作業用の権限付与](../operations/management-vm-access.md#付与と接続)に沿って、本人の VM ログイン権限を作業時間に限定します。組織が承認した Windows 作業端末に Azure CLI と OpenSSH を用意し、次のコマンドで Entra SSH を確認します。 [プライベート IP を使う `az ssh vm`](https://learn.microsoft.com/en-us/cli/azure/ssh#az-ssh-vm) · [Entra SSH の条件付きアクセス](https://learn.microsoft.com/en-us/entra/identity/devices/howto-vm-sign-in-azure-ad-linux#enforce-conditional-access-policies)

   ```powershell
   Test-NetConnection -ComputerName '<MANAGEMENT_VM_PRIVATE_IP>' -Port 22
   az extension add --name ssh --upgrade
   az login --tenant '<AZURE_TENANT_ID>'
   az ssh vm --ip '<MANAGEMENT_VM_PRIVATE_IP>'
   ```

2. 企業経路で管理 VM へ接続・再接続できることと、通常保守に必要な到達性を確認してから切替を承認します。既存の Bastion セッションを閉じ、作業用の SSH 許可、VM ログイン権限、保守グループへの所属を回収します。
3. `.local/<environment>/state/latest.json` の `outputs.managementBastion` を使い、Bastion 本体、Public IP、NSG、専用サブネットが今回の環境に属することを確認します。管理 VM サブネットの NSG で、旧 `AzureBastionSubnet` の CIDR を送信元とする `allow-bastion-ssh-ingress` を照合して削除します。Bastion 本体を削除し、関連付けが解除されてから専用の Public IP と `AzureBastionSubnet` を削除します。最後に、Bastion 専用の NSG を削除します。
4. 環境の保護 params の `management.accessMode` を `private` に切り替えます。`network.subnetPrefixes` の `bastion` を削除し、`management.bastionAllowedSourceCidrs` を `[]` に設定して、[第05章](../setup/05-build-infra.md#5-4-azd-upを実行する)の手順で基盤に反映します。管理 VM の NSG に `allow-bastion-ssh-ingress` がないことを確認します。手順1の作業用の許可と権限で企業経路の新規接続を確認し、回収後に切替結果と回収記録を保護領域に保存します。

## 踏み台から管理 VM にプライベート接続できない場合

会社の踏み台を Bastion の作業端末として使う場合は、踏み台のブラウザーで Azure ポータルにサインインでき、Bastion の HTTPS 443 に到達できることを確認します。ブラウザーから Bastion 宛てに使う承認済みの公開 IPv4 CIDR を `management.bastionAllowedSourceCidrs` に指定し、第05章の `azd up` で反映します。 [Bastion の公開入口](https://learn.microsoft.com/azure/bastion/bastion-nsg#azurebastionsubnet)

会社の踏み台を Bastion の代替経路にする場合は、企業ハブとのピアリング、VPN、ExpressRoute などで管理 VM までの往路と復路を先に用意します。企業経路でプライベート到達が確認できたら、上の切替手順を実施します。 [構築後のハブ＆スポーク接続](hub-spoke.md) · [VNet ピアリングとオンプレミス接続](https://learn.microsoft.com/azure/virtual-network/virtual-network-peering-overview#gateways-and-on-premises-connectivity)
