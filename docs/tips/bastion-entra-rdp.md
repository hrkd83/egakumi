# Azure Bastion から本人の Entra ID で管理 VM に接続する

[ドキュメント一覧](../README.md) · [管理 VM の保守と回収の詳細](../operations/management-vm-access.md)

基盤構築後に Windows 管理 VM を保守する場合は、Azure ポータルから Bastion Basic `bas-<stem>` を経由して RDP で接続します。`ManagementSubnet` の管理 VM `vm-<stem>-management` は、`AzureBastionSubnet` から自身のプライベート IP 宛の TCP 3389 を許可します。 [基盤の管理経路を確認する](../setup/06-verify-infra.md#管理経路を確認する)

## 作業時間だけ VM ログイン権限を付与する

1. Azure ポータルで対象の管理 VM を開き、**アクセス制御 (IAM) → アクセスの確認 → マイ アクセスの表示** で本人の現在の権限を確認します。グループや上位スコープから継承された割り当ても含めます。対象 VM、NIC、Bastion の読取権限と VM の `AADLoginForWindows` 拡張も確認します。 [Azure RBAC のアクセス確認](https://learn.microsoft.com/ja-jp/azure/role-based-access-control/check-access)
2. 組織で PIM を利用している場合は、対象 VM の **仮想マシンのユーザー ログイン**（`Virtual Machine User Login`）の適格な割り当てを、作業時間に合わせて有効化します。手動で付与する場合は、対象 VM の **アクセス制御 (IAM) → 追加 → ロールの割り当ての追加** を開き、同じロールを選びます。メンバーに担当者本人を指定し、**レビューと割り当て**で確定します。割り当て ID、終了予定時刻、回収担当を保護された作業記録に控えます。 [管理 VM の権限付与と接続](../operations/management-vm-access.md#付与と接続)

## 本人の Entra ID で RDP 接続する

1. 対象 VM の **接続 → Bastion** を開き、プロトコルに **RDP**、認証の種類に **Microsoft Entra ID (Preview)** を選びます。ゲスト用のローカルパスワード入力画面を選ばず、Entra の認証画面で本人としてサインインします。 [Bastion の Entra RDP](https://learn.microsoft.com/azure/bastion/bastion-connect-vm-rdp-windows)
2. PowerShell で `hostname` と `whoami` を実行し、対象 VM と本人を照合します。作業に応じて[管理 VM からの配備](../operations/management-vm-access.md#管理-vm-から配備する)または[管理 VM の保守操作](../operations/management-client.md)へ進みます。

## 作業用アクセスを回収する

作業を終了したら VM 内の CLI と RDP セッションからサインアウトします。PIM ロールは無効化し、手動付与の場合は対象 VM の IAM で今回の割り当てを削除します。権限の反映後に本人の新規 Entra RDP 接続が拒否されることを確認します。 [管理 VM の回収と確認](../operations/management-vm-access.md#回収と実環境での確認)
