# Azure Bastion から本人の Entra ID で管理 VM に接続する

[ドキュメント一覧](../README.md) · [管理 VM の保守と回収の詳細](../operations/management-vm-access.md)

基盤構築後に管理 VM を保守する場合は、Azure ポータルから Bastion Basic を経由して SSH します。管理 VM はプライベート IP で接続し、第05章で配備した Bastion 専用サブネットと管理 VM 間の TCP 22 規則を使います。 [基盤の管理経路を確認する](../setup/05-build-infra.md#管理経路を確認する)

## 作業時間だけ VM ログイン権限を付与する

1. Azure ポータルで対象の管理 VM を開き、**アクセス制御 (IAM) → アクセスの確認 → マイ アクセスの表示** で本人の現在の権限を確認します。グループや上位スコープから継承された割り当ても含めます。対象 VM、NIC、Bastion の読取権限と VM の Entra SSH 拡張も確認します。 [Azure RBAC のアクセス確認](https://learn.microsoft.com/ja-jp/azure/role-based-access-control/check-access)
2. 組織で PIM を利用している場合は、対象 VM の **仮想マシンのユーザー ログイン**（`Virtual Machine User Login`）の適格な割り当てを、作業時間に合わせて有効化します。手動で付与する場合は、対象 VM の **アクセス制御 (IAM) → 追加 → ロールの割り当ての追加** を開き、同じロールを選びます。メンバーに担当者本人を指定し、**レビューと割り当て**で確定します。割り当て ID、終了予定時刻、回収担当を保護された作業記録に控えます。 [管理 VM の権限付与と接続](../operations/management-vm-access.md#付与と接続)

## 本人の Entra ID で SSH する

1. 対象 VM の **接続 → Bastion** を開き、プロトコルに **SSH**、認証の種類に **Microsoft Entra ID** を選びます。ブラウザーでポップアップがブロックされた場合は、**新しいブラウザー タブで開く** のチェックを外して同じタブで接続します。 [Bastion の Entra SSH](https://learn.microsoft.com/ja-jp/azure/bastion/bastion-entra-id-authentication#connect-using-entra-id-authentication)
2. シェルに `hostname -s` と `id -un` を入力し、対象 VM と本人の Linux ユーザー名を確認します。保守クライアントを使う場合は、[保守グループへの追加手順](../operations/management-vm-access.md#保守グループに作業者を追加する)で `core-maintenance` の作業時の所属も確認します。

## 作業用アクセスを回収する

作業を終了したら VM 内の CLI セッションからサインアウトし、SSH を閉じます。OS 管理者は今回追加した `core-maintenance` の所属を回収します。PIM ロールは無効化し、手動付与の場合は対象 VM の IAM で今回の割り当てを削除します。権限の反映後に本人の新規 Entra SSH 接続が拒否されることを確認します。 [管理 VM の回収と確認](../operations/management-vm-access.md#回収と実環境での確認)
