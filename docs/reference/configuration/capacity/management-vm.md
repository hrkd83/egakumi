# 管理VMとビルドVMの容量

[3環境の初期配備値](../environment-capacity.md)

Windows管理VMは `Standard_D2s_v5`（2 vCPU・8 GiB）、OSディスクは `StandardSSD_LRS` 128 GiBです。管理ツール実行時のメモリとディスク使用量に合わせて設定します。初回配備前に指定リージョンでWindows ServerのMarketplaceイメージの実版を解決します。再実行時は既存VMが使う版を照合します。 [管理VMの設定](../../../../infra/config/capacity/management-vm.json) · [Azure VMのイメージ一覧](https://learn.microsoft.com/azure/virtual-machines/windows/cli-ps-findimage)

Linuxビルドでは作業ごとに `Standard_D2as_v6`（2 vCPU・8 GiB）のVMを1台作成し、終了時に回収します。試験時はWindows管理VMに加えて、Linux用のVM SKUの利用可否とvCPUの空きを確認します。 [Dasv6シリーズの仕様](https://learn.microsoft.com/azure/virtual-machines/sizes/general-purpose/dasv6-series)
