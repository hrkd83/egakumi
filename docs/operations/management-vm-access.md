# Windows 管理VMに保守担当者本人で接続する

管理 VM は Windows Server で稼働し、プライベート IP と `AADLoginForWindows` 拡張を使います。独立 VNet の標準経路は、Azure ポータルから Azure Bastion Basic を経由する Microsoft Entra ID の RDP 接続です。会社の承認済みプライベート経路から接続する構成も選べます。 [構築時の接続確認](../setup/06-verify-infra.md#管理経路を確認する)

## 事前確認

- 作業票に対象 VM、担当者本人の対象テナント内 Object ID、開始・終了予定、作業内容、回収担当を記録します。実値を含む記録は保護領域で扱います。
- 標準経路では、承認済み Windows 作業端末の Microsoft Edge または Google Chrome から Azure ポータルを使います。実際の送信元公開 IPv4 が `management.bastionAllowedSourceCidrs` に含まれ、Bastion `bas-<stem>` から `ManagementSubnet` の Windows VM `vm-<stem>-management` に TCP 3389 で接続できることを確認します。許可は `AzureBastionSubnet` から対象 VM のプライベート IP `/32` に絞ります。Azure ポータルから Bastion を使う Microsoft Entra ID 認証付きの RDP はパブリックプレビューです。 [Bastion の Entra ID 認証](https://learn.microsoft.com/azure/bastion/bastion-entra-id-authentication)
- 企業の承認済みプライベート経路では `management.accessMode` を `private` とし、VM 側で見える送信元 CIDR を `management.rdpSourceCidrs` に指定します。踏み台上の Windows RDP クライアントで Web アカウントを使う場合は、Entra に登録された VM のホスト名を使い、踏み台からその名前が対象 VM のプライベート IP に解決されることを確認します。 [Windows VM の Entra RDP](https://learn.microsoft.com/entra/identity/devices/howto-vm-sign-in-azure-ad-windows)
- 管理 VM のシステム割り当て ID と `AADLoginForWindows` の異常がないことを確認します。Bastion 経由では、担当者が対象 VM、NIC、Bastion を読み取れることを確認します。ピアリング先の Bastion を使う場合は対象 VNet の読み取りも確認します。 [ポータル RDP の前提と障害切り分け](https://learn.microsoft.com/troubleshoot/azure/bastion/troubleshoot-bastion-entra-id-portal-rdp)

## 付与と接続

1. IAM の「アクセスの確認」で、本人への直接付与、グループ経由、上位スコープからの VM ログイン権限を照合します。付与前には、対象 VM までの接続経路を維持した状態で本人の新規 RDP 接続が拒否されることを確認します。
2. 通常の担当者には対象 VM のスコープで `Virtual Machine User Login` を作業時間に限って付与します。PIM を利用する場合は本人が作業時に有効化します。手動付与の場合は今回の割当 ID と回収予定時刻を作業票に保護します。ゲストの管理者作業は別途承認したときに `Virtual Machine Administrator Login` を使用します。 [PIM ロールの有効化](https://learn.microsoft.com/entra/id-governance/privileged-identity-management/pim-resource-roles-activate-your-roles)
3. Azure ポータルで対象 VM の **接続 → Bastion** を開き、プロトコルで **RDP**、認証方法で **Microsoft Entra ID (Preview)** を選びます。本人のアカウントで認証します。企業の承認済みプライベート経路を選んだ場合は、踏み台から前節で確認した対象ホスト名を使って本人で接続します。
4. セッション内で `hostname` と `whoami` を実行して対象 VM と本人を照合します。作業に応じて[管理 VM からの配備](#管理-vm-から配備する)または[Azure CLI と SSMS の保守手順](management-client.md#管理vmから保守データを取得する)へ進みます。RDP、ゲストの Azure CLI、SSMS はそれぞれ本人で認証します。条件付きアクセスの適用状況とデバイス判定は対応する Entra サインインログを運用担当者が照合します。

## 管理 VM から配備する

初期構築の配備は[第13章](../setup/13-prepare-management-vm.md)までと同じローカルPCで続けます。以下は[第18章の初回保管](../setup/18-verify-deployment.md#構築記録を保管する)以降の運用手順です。管理VMを初めて使う場合は[ツールの準備](../setup/13-prepare-management-vm.md#management-tools)を済ませます。作業端末ごとにロックは独立しています。同じ環境への書き込みは一度に一台に絞り、担当を切り替えるときに進行中の操作を確認します。

| 順序 | 場所 | 作業と確認 |
| --- | --- | --- |
| 1 | 手元 | 配備するコンポーネント、承認済みのコミット、対象環境、必要な権限、復旧手順を確定する。 |
| 2 | 管理 VM | [本人接続](#付与と接続)とAzure CLIの本人認証を確認し、下記の手順で公開資材を更新する。[維持管理資料の最新版を復元](common.md#対象環境と記録を確認する)し、現物と照合する。 |
| 3 | 管理 VM | [配備前確認](../setup/13-prepare-management-vm.md#13-4-配備前確認を行う)に従い、VM 内で Azure CLI の本人認証、対象 SQL の Private Endpoint、ODBC Driver 18 と `pyodbc`、対象 DB での `dbo` 接続を確認する。 |
| 4 | 管理 VM | [個別配備](deployment.md#同じ環境を更新する)の計画を確認し、同じ対象と引数に `--execute` を追加して一度だけ実行する。Windows では配備用の Python を使う。 |
| 5 | 管理 VM と Azure | 今回の配備記録と Azure のジョブ・稼働版を照合し、[動作テスト](../testing/integration-tests.md)を行う。更新した維持管理資料を保存・照合してから[権限を回収](#回収と実環境での確認)する。 |

### 公開資材と保護ファイルの受け渡し

- **公開資材**　検査済みの変更をマージし、VM のリポジトリ直下で `git status --short --untracked-files=all`、`git branch --show-current`、`git remote get-url origin` を確認します。変更がなく、現在のブランチが `main` で `origin` が承認済みの取得元と一致したら `git fetch origin main --no-tags` を実行します。`git rev-parse FETCH_HEAD` と `git rev-parse origin/main` がどちらも予定した完全なコミット ID と一致することを確認します。`git merge --ff-only '<TARGET_COMMIT>'` の `<TARGET_COMMIT>` を照合済みの完全な ID に置き換えて実行し、`git rev-parse HEAD` と作業ツリーを再確認します。違いがあれば変更を残したまま停止します。
- **保護ファイル**　専用ストレージのBlobの標準ホスト名が管理VMでPrivate EndpointのIPに解決されることと、[コンテナー限定の本人権限](../setup/05-build-infra.md#maintenance-access)を確認します。作業ごとに[維持管理資料](maintenance-records.md)を `restore` と `verify` で照合します。既存の Portal 認証鍵を使う場合は `state/portal-api-auth-key.json` が必要です。記録が異なる場合は別の新しいチェックアウトに復元し、既存の記録と比較します。鍵の再作成や別環境の記録の流用はしません。
- **Bastion のクリップボード**　公開コミット ID などの短い非秘密テキストに限ります。上部のクリップボードを開き、編集欄に入力して **OK** で確定します。開き直して照合し、VM 内のテキストエディターでも一致を確認します。古い内容が残ったら実行を止めます。配備処理が起動時にクリップボードを読み直す方式は避けます。

### 配備の起動と分担

配備は管理 VM にサインインした DBA 本人の権限で行います。RDP の接続、手元の Azure CLI 認証、Managed Run Command の成功だけでは VM 内の本人認証を確認できません。Managed Run Command は端末の準備や承認済みの資材搬入に使い、本人の認証キャッシュをコピーしたり、システム権限で本人のセッションを操作したりしません。

操作支援ツールが端末でコマンドを実行できない場合は、担当者が事前に対象・起動方法・停止条件を確認し、長いコマンドを転記せずに済むよう準備します。専用の起動ファイルを用意する場合は、次を守ります。

1. 実行する版とコンポーネントを固定し、正式な配備入口を呼び出す内容を確認します。秘密を埋め込まず、既存のファイルを上書きせずに配置し、転送前後のハッシュを照合します。
2. 起動ファイルを一つに絞り、自動起動は設定しません。本人が起動と必要な認証を行い、支援側が進行と結果を確認します。
3. 単体配備で `--image-digest` を指定すると、通常のビルドやソースからの再利用判定を省きます。指定前に対象コミットのソース、ビルド記録、ACR の世代、イメージの digest、一時資源の回収結果を照合します。

### 停止時の再開と完了確認

| 状況 | 次の操作 |
| --- | --- |
| Bastion が黒画面、`ConnectionBusy`、`ConnectionUnavailable` | 既存の接続タブと対象 VM の状態を確認する。表示だけの問題は再描画を試す。実行中の接続を残し、重複接続や配備の再実行を避ける。 |
| 配備前の照合で停止 | 不一致を解消し、計画からやり直す。保護記録やロックファイルを削除して進めない。 |
| 実行中の切断や SQL の失敗 | 配備履歴と SQL ジョブを照合し、実行中なら待つ。一時権限の回収が未確認なら [Gateway](../setup/15-deploy-gateway.md) または [Portal](../setup/16-deploy-portal.md) の復旧手順を使い、[停止した工程から再開](deployment.md#アプリ配備の途中で失敗した場合)する。 |
| 配備終了 | 今回の終了結果・配備記録、必要な SQL 移行と一時権限回収、稼働中のイメージと正常性を照合する。Portal では公開ヘルスと、API 試用が有効な場合は認証ヘルスも確認する。業務 API の試験結果は別に記録する。 |

変更した資料は管理VMで[`save` と `verify` を実行して世代を確認](maintenance-records.md)します。終了時は今回の作業用ウィンドウを閉じます。一時ファイルの場所とハッシュ、Run Command の対象と名前を照合し、今回作成したものだけを回収します。使用中のため残ったものは保護された作業記録に残し、使用終了後に再確認します。

## 回収と実環境での確認

1. SQL の処理を完了して SSMS の接続を閉じます。DBA は今回付与した権限を回収し、アクセス可能だった対象 DB への新規接続が拒否されることを担当者本人と確認します。
2. Azure データ権限を回収し、新規操作の拒否を確認します。ゲストの本人用 CLI で `az logout` し、RDP セッションからサインアウトします。切断済みのセッションが残っていれば OS 管理者が対象を確認して終了します。
3. PIM で有効化したロールを無効化します。手動付与の場合は今回の ID の割当を削除します。VM への到達を維持して、反映後の新規 Entra RDP 接続が拒否されることを確認します。付与前、保守中、回収後の結果を保護領域に記録します。

## ゲストを復旧する

初期化の Managed Run Command は、ホスト時刻と監査を設定し、`management.adminUsername` で指定した初期ローカル管理者を無効化します。対象 VM の Run Command `configure-windows-management` が `Succeeded`、終了コード `0` で、出力に `Windows management configuration verified.` があることを照合します。 [Windows の Managed Run Command](https://learn.microsoft.com/azure/virtual-machines/windows/run-command-managed)

Entra RDP が使えないときは、復旧権限を承認済みの担当者に一時付与し、対象 VM に限定した Run Command で VM Agent、RDP、Entra 拡張の状態を診断します。Run Command は VM Agent が稼働しているときに使えます。ローカルログインが必要な場合は VMAccess で既存の対象アカウントに新しいパスワードを設定し、承認済みの RDP 経路で復旧します。VMAccess は無効化した既存アカウントを有効にします。復旧後は `AADLoginForWindows` を再実行して本人の Entra RDP を確認し、ローカル管理者を再び無効化して、復旧操作の一時権限を回収します。資格情報は保護領域で扱います。 [Windows VM の RDP と管理者パスワードの復旧](https://learn.microsoft.com/troubleshoot/azure/virtual-machines/windows/reset-rdp) · [VMAccess 拡張](https://learn.microsoft.com/azure/virtual-machines/extensions/vmaccess-windows)

配備後は、本人に付与したロールの前後での接続、ローカル管理者の無効化、復旧権限の対象範囲と実際の復旧経路、Windows イベントの Log Analytics 着信を確認します。基盤資材のローカル検証とは別に記録します。
