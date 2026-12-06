# Windows 管理VMに保守担当者本人で接続する

管理 VM は Windows Server で稼働し、プライベート IP と `AADLoginForWindows` 拡張を使います。独立 VNet の標準経路は、Azure ポータルから Azure Bastion Basic を経由する Microsoft Entra ID の RDP 接続です。会社の承認済みプライベート経路から接続する構成も選べます。 [構築時の接続確認](../setup/05-build-infra.md#管理経路を確認する)

## 事前確認

- 作業票に対象 VM、担当者本人の対象テナント内 Object ID、開始・終了予定、作業内容、回収担当を記録します。実値を含む記録は保護領域で扱います。
- 標準経路では、承認済み Windows 作業端末の Microsoft Edge または Google Chrome から Azure ポータルを使います。実際の送信元公開 IPv4 が `management.bastionAllowedSourceCidrs` に含まれ、Bastion `bas-<stem>` から `ManagementSubnet` の Windows VM `vm-<stem>-management` に TCP 3389 で接続できることを確認します。許可は `AzureBastionSubnet` から対象 VM のプライベート IP `/32` に絞ります。Azure ポータルから Bastion を使う Microsoft Entra ID 認証付きの RDP はパブリックプレビューです。 [Bastion の Entra ID 認証](https://learn.microsoft.com/azure/bastion/bastion-entra-id-authentication)
- 企業の承認済みプライベート経路では `management.accessMode` を `private` とし、VM 側で見える送信元 CIDR を `management.rdpSourceCidrs` に指定します。踏み台上の Windows RDP クライアントで Web アカウントを使う場合は、Entra に登録された VM のホスト名を使い、踏み台からその名前が対象 VM のプライベート IP に解決されることを確認します。 [Windows VM の Entra RDP](https://learn.microsoft.com/entra/identity/devices/howto-vm-sign-in-azure-ad-windows)
- 管理 VM のシステム割り当て ID と `AADLoginForWindows` の異常がないことを確認します。Bastion 経由では、担当者が対象 VM、NIC、Bastion を読み取れることを確認します。ピアリング先の Bastion を使う場合は対象 VNet の読み取りも確認します。 [ポータル RDP の前提と障害切り分け](https://learn.microsoft.com/troubleshoot/azure/bastion/troubleshoot-bastion-entra-id-portal-rdp)

## 付与と接続

1. IAM の「アクセスの確認」で、本人への直接付与、グループ経由、上位スコープからの VM ログイン権限を照合します。付与前には、対象 VM までの接続経路を維持した状態で本人の新規 RDP 接続が拒否されることを確認します。
2. 通常の担当者には対象 VM のスコープで `Virtual Machine User Login` を作業時間に限って付与します。PIM を利用する場合は本人が作業時に有効化します。手動付与の場合は今回の割当 ID と回収予定時刻を作業票に保護します。ゲストの管理者作業は別途承認したときに `Virtual Machine Administrator Login` を使用します。 [PIM ロールの有効化](https://learn.microsoft.com/entra/id-governance/privileged-identity-management/pim-resource-roles-activate-your-roles)
3. Azure ポータルで対象 VM の **接続 → Bastion** を開き、プロトコルで **RDP**、認証方法で **Microsoft Entra ID (Preview)** を選びます。本人のアカウントで認証します。企業の承認済みプライベート経路を選んだ場合は、踏み台から前節で確認した対象ホスト名を使って本人で接続します。
4. セッション内で `hostname` と `whoami` を実行して対象 VM と本人を照合し、[Azure CLI と SSMS の保守手順](management-client.md#管理vmから保守データを取得する)へ進みます。RDP、ゲストの Azure CLI、SSMS はそれぞれ本人で認証します。条件付きアクセスの適用状況とデバイス判定は対応する Entra サインインログを運用担当者が照合します。

## 回収と実環境での確認

1. SQL の処理を完了して SSMS の接続を閉じます。DBA は今回付与した権限を回収し、アクセス可能だった対象 DB への新規接続が拒否されることを担当者本人と確認します。
2. Azure データ権限を回収し、新規操作の拒否を確認します。ゲストの本人用 CLI で `az logout` し、RDP セッションからサインアウトします。切断済みのセッションが残っていれば OS 管理者が対象を確認して終了します。
3. PIM で有効化したロールを無効化します。手動付与の場合は今回の ID の割当を削除します。VM への到達を維持して、反映後の新規 Entra RDP 接続が拒否されることを確認します。付与前、保守中、回収後の結果を保護領域に記録します。

## ゲストを復旧する

初期化の Managed Run Command は、ホスト時刻と監査を設定し、`management.adminUsername` で指定した初期ローカル管理者を無効化します。対象 VM の Run Command `configure-windows-management` が `Succeeded`、終了コード `0` で、出力に `Windows management configuration verified.` があることを照合します。 [Windows の Managed Run Command](https://learn.microsoft.com/azure/virtual-machines/windows/run-command-managed)

Entra RDP が使えないときは、復旧権限を承認済みの担当者に一時付与し、対象 VM に限定した Run Command で VM Agent、RDP、Entra 拡張の状態を診断します。Run Command は VM Agent が稼働しているときに使えます。ローカルログインが必要な場合は VMAccess で既存の対象アカウントに新しいパスワードを設定し、承認済みの RDP 経路で復旧します。VMAccess は無効化した既存アカウントを有効にします。復旧後は `AADLoginForWindows` を再実行して本人の Entra RDP を確認し、ローカル管理者を再び無効化して、復旧操作の一時権限を回収します。資格情報は保護領域で扱います。 [Windows VM の RDP と管理者パスワードの復旧](https://learn.microsoft.com/troubleshoot/azure/virtual-machines/windows/reset-rdp) · [VMAccess 拡張](https://learn.microsoft.com/azure/virtual-machines/extensions/vmaccess-windows)

配備後は、本人に付与したロールの前後での接続、ローカル管理者の無効化、復旧権限の対象範囲と実際の復旧経路、Windows イベントの Log Analytics 着信を確認します。基盤資材のローカル検証とは別に記録します。
