# 管理VMに保守担当者本人で接続する

管理 VM はプライベート IP で稼働し、Linux の Microsoft Entra SSH 拡張とシステム割り当てマネージド ID で本人の SSH ログインを認可します。独立 VNet では、Azure ポータルから [第05章](../setup/05-build-infra.md#管理経路を確認する)で配備した Azure Bastion Basic と常設の SSH 経路を使います。VM ログイン権限とゲスト OS の保守グループ所属は作業時間に限定します。

## 事前確認

- 保守申請で、対象のテナント・サブスクリプション・管理VM、担当者本人の対象テナント内Object ID、開始・終了予定、使用する接続経路、必要な操作と対象資源を照合します。付与と回収の担当者を決め、記録は保護領域で管理します。
- 対象 VM のリソース ID とプライベート IP、Bastion の名前とリソースグループを確認します。標準経路では、組織が承認したブラウザーを用意し、Azure ポータルから Bastion への接続に使う公開 IPv4 が、第04章で指定して第05章で反映した `management.bastionAllowedSourceCidrs` に含まれることを確認します。 [第04章の構築入力](../setup/04-params.md)
- 標準経路では、管理 VM サブネットの NSG で、`AzureBastionSubnet` の CIDR から対象 VM のプライベート IP `/32` への TCP 22 が許可されていることを確認します。企業の承認済みプライベート経路を使用する場合は、[企業の踏み台からの接続手順](../tips/management-jump-host.md#踏み台から管理-vm-にプライベート接続できる場合)で作業用の SSH 許可を準備します。
- ゲストの `AADSSHLoginForLinux` 拡張が正常であることを確認します。VM からは、システム割り当て ID の IMDS、Entra の認証・RBAC 照合エンドポイント、SSH 拡張のパッケージ取得先へ到達できる必要があります。 [Entra SSH の前提](https://learn.microsoft.com/en-us/entra/identity/devices/howto-vm-sign-in-azure-ad-linux)
- Bastion では対象 VM、NIC、Bastion リソースの読み取り権限が必要です。既存権限で不足する場合は、必要な対象に `Reader` を付与します。ピアリング先の Bastion を使う場合は対象 VNet の読み取りも確認します。 [Bastion の Entra 認証要件](https://learn.microsoft.com/en-us/azure/bastion/bastion-entra-id-authentication)
- 組織が PIM を採用している場合は、管理 VM スコープで `Virtual Machine User Login` の適格な割り当てを用意し、担当者が作業時に有効化します。ゲストの `core-maintenance` 所属にも作業時間と回収担当を設定します。ローカル復旧管理者の SSH 鍵は復旧用資格情報として別に管理します。 [Azure リソースの PIM ロールを割り当てる](https://learn.microsoft.com/en-us/entra/id-governance/privileged-identity-management/pim-resource-roles-assign-roles)

## 付与と接続

1. IAM の「アクセスの確認」でグループ経由や上位スコープから継承した VM ログイン権限も照合します。作業用ロールを有効化する前に、使用する管理経路で新規 Entra SSH が拒否されることを確認します。
2. PIM を利用する担当者は、対象 VM の `Virtual Machine User Login` を必要な作業時間に合わせて有効化します。Azure ポータルでは、表示言語に応じて **Virtual Machine User Login** または **仮想マシンのユーザー ログイン** を選びます。手動で付与する場合は、権限管理者が同じロールを対象 VM のスコープに限定して付与し、割り当て ID と回収予定時刻を保護された保守記録に控えます。 [PIM ロールの有効化](https://learn.microsoft.com/en-us/entra/id-governance/privileged-identity-management/pim-resource-roles-activate-your-roles) · [Azure CLI での RBAC 割り当て](https://learn.microsoft.com/en-us/azure/role-based-access-control/role-assignments-cli)

   ```text
   az role assignment create --assignee-object-id '<OPERATOR_OBJECT_ID_IN_AZURE_TENANT>' --assignee-principal-type User --role 'Virtual Machine User Login' --scope '<MANAGEMENT_VM_RESOURCE_ID>' --query id --output tsv
   ```

3. 担当者本人のアカウントで Azure ポータルにサインインし、対象のテナント、サブスクリプション、管理 VM を照合します。VM の **接続 → Bastion** を開き、プロトコルに **SSH**、認証の種類に **Microsoft Entra ID** を選んで接続します。ポップアップがブロックされる場合は「新しいブラウザー タブで開く」をオフにして接続します。Microsoft Entra ID が候補に出ない場合は、VM 拡張の状態とログイン権限を照合し、ロールの反映後に接続画面を開き直します。 [Bastion の Entra SSH](https://learn.microsoft.com/en-us/azure/bastion/bastion-entra-id-authentication#connect-using-entra-id-authentication) · [RBAC の反映と再サインイン](https://learn.microsoft.com/en-us/azure/role-based-access-control/troubleshooting#symptom---role-assignment-changes-are-not-being-detected)

   企業の承認済みプライベート経路を選んだ環境では、[企業の踏み台からの接続手順](../tips/management-jump-host.md#踏み台から管理-vm-にプライベート接続できる場合)を使います。

4. 最初の SSH セッションで `hostname -s` と `id -un` を実行し、対象 VM と本人の Linux ユーザー名を確認します。保守クライアントを使う場合は、`id -nG` で既存の所属も確認します。

### 保守グループに作業者を追加する

`core-maintenance` は基盤配備時に管理 VM 上に作られます。OS 管理者は保守クライアントを使う担当者が未所属の場合に限り、照合した Linux ユーザーを作業時間だけ追加します。

OS 管理者が Azure ポータルから実施する場合は、対象の管理 VM の **操作 → 実行コマンド → RunShellScript** を別タブで開きます。実行コマンドは root 権限で動作します。`<OPERATOR_LINUX_USER>` を、作業者が SSH で `id -un` を実行して確認したユーザー名に置き換えます。 [Linux VM の実行コマンド](https://learn.microsoft.com/ja-jp/azure/virtual-machines/linux/run-command#azure-portal)

```sh
set -eu
operator='<OPERATOR_LINUX_USER>'
groups=$(id -nG -- "$operator")
case " $groups " in
  *" core-maintenance "*) printf '%s\n' 'core-maintenance: 既存の所属' ;;
  *) gpasswd --add "$operator" core-maintenance ;;
esac
getent group core-maintenance
```

`getent group core-maintenance` の結果に対象ユーザーが表示されることを確認し、今回追加した所属を回収対象として記録します。途中で画面が切断されて結果が不明な場合は、同じ VM の `RunShellScript` で `getent group core-maintenance` だけを実行し、現在の所属を確認します。作業者は既存の SSH セッションを `exit` で終了して再接続し、`id -nG` で `core-maintenance` が表示されることを確認します。

OS 管理者が管理者シェルを使う場合も、本人の Linux ユーザー名と既存の所属を照合してから `sudo gpasswd --add '<OPERATOR_LINUX_USER>' core-maintenance` を実行できます。対象資源の一時権限、ゲスト内での本人認証、SQL 保守は[管理 VM の保守操作](management-client.md#管理vmから保守データを取得する)を参照します。

## 回収と実環境での確認

1. 担当者は保守クライアントやSQLの処理を終了します。SQL接続の残りがあれば、SQL管理者が対象セッションを確認して終了します。SQL利用者を作成した場合は、SQL管理者が今回分を回収し、担当者はSSH接続を保った状態で新規のSQL接続が拒否されることを確認します。保守対象のAzure RBACでも今回分を回収し、その資源への新規操作の拒否を確認します。
2. 担当者はゲスト内の Azure CLI でサインアウトし、SSH からログアウトします。残った対象セッションは OS 管理者が終了を確認します。OS 管理者は今回追加した保守グループ所属を回収します。PIM で有効化したロールは無効化し、手動で付与した場合は権限管理者が保護記録に控えた今回の割り当て ID を削除します。

   ```text
   az role assignment delete --ids '<CREATED_ROLE_ASSIGNMENT_ID>'
   ```

   ```bash
   sudo gpasswd --delete '<OPERATOR_LINUX_USER>' core-maintenance
   ```

3. TCP 到達を保った状態で、権限の回収が反映された後の新規 Entra SSH 接続が拒否されることを確認します。企業経路で今回用意した作業用の SSH 許可は、この確認後に回収します。付与前、保守中、回収後の結果を保護された報告に記録します。

4. SSHの有効設定を担当者のログイン名とローカル復旧管理者名それぞれで確認します。OpenSSHは既定でホーム内の公開鍵ファイルを参照し、一致した場合はEntra拡張の認証コマンドへ進みません。担当者が管理できるローカル公開鍵でログインできる構成では、Azure RBACを削除してもすべての認証経路の回収を確認できません。新規環境で担当者の代替認証の拒否と、復旧管理者の鍵・Serial Consoleを個別に確認します。 [OpenSSHの設定仕様](https://github.com/openssh/openssh-portable/blob/master/sshd_config.5)

空環境から構築した構成では、証明書の無人処理用IDを[専用ACA Job](certificate-jobs.md)へ割り当てます。管理VMで一時的なイメージビルド権限を使う時間帯は、通常のSSH保守と重ねません。

## 既存の独立 VNet に Bastion 本体を配備する

既存の専用 `AzureBastionSubnet` と関連付け済みの NSG、Standard SKU の静的 Public IP、対象環境の Log Analytics ワークスペースを照合します。[Bastion 本体の Bicep 資材](../../infra/modules/network/bastion-host.bicep)は、Bastion Basic 本体と `BastionAuditLogs` の診断設定を対象とするため、この範囲を `azd up` とは独立して配備できます。

部分配備用の ARM パラメーターファイルは保護領域に用意します。対象環境から `resourceStem`、`location`、`tags` を確認し、`diagnosticSettingProperties` に環境内の Log Analytics ワークスペースを送信先とする `BastionAuditLogs` の設定を指定します。

```sh
az deployment group what-if --subscription '<AZURE_SUBSCRIPTION_ID>' \
  --resource-group '<NETWORK_RESOURCE_GROUP>' --mode Incremental \
  --template-file infra/modules/network/bastion-host.bicep \
  --parameters '@<PROTECTED_BASTION_ARM_PARAMETERS_FILE>'
```

What-If で Bastion 本体と専用の診断設定を照合します。稼働中の Standard を Basic に切り替えるときは、保守時間を確保して既存のセッションを閉じ、Bastion 本体を削除します。削除完了と Public IP の関連付け解除を確認したら、上と同じ引数で `az deployment group create` を実行します。 [Bastion の SKU 変更仕様](https://learn.microsoft.com/en-us/azure/bastion/bastion-sku-comparison#upgrade-considerations)

配備後は Bicep の `dnsName` 出力または Azure ポータルで新しいホスト名を確認します。[第05章の管理経路の確認項目](../setup/05-build-infra.md#管理経路を確認する)を照合し、ポータルから本人で接続します。

## 復旧時のファイル転送

承認済みの復旧作業で SCP が必要な場合は、管理 VM のプライベート IP に到達できる[企業の管理経路](../tips/management-jump-host.md#踏み台から管理-vm-にプライベート接続できる場合)を使い、`management.adminUsername` と対応する復旧用 SSH 鍵で接続します。この認証は Entra の `Virtual Machine User Login` ロールの対象外です。作業後は SCP を終了し、作業用の SSH 許可を回収します。Bastion のネイティブ接続によるファイル転送には Standard 以上が必要です。 [Bastion のファイル転送要件](https://learn.microsoft.com/en-us/azure/bastion/vm-upload-download-native)

## 復旧時のSerial Console

Serial Consoleは復旧時に使います。承認された担当者に`Virtual Machine Contributor`か相当の権限があり、VMのブート診断が有効であることを確認します。カスタムのブート診断ストレージを導入した場合は、そのストレージへの要件も確認します。復旧用パスワードやSSH鍵は通常の権限付与に含めません。 [Linux Serial Consoleの公式条件](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/serial-console-linux)

### Serial Consoleのローカル認証を準備する

初期構築は`management.adminUsername`へローカル認証用パスワードを設定し、SSHのパスワード認証無効と公開鍵を維持します。このパスワードはSerial専用の認可機能ではなく、VM内のローカル認証にも使えます。Serial Consoleへ接続する人間には、Azure側の接続権限・サービス条件と、VM内のユーザー名／パスワードの両方が必要です。[Linux Serial Consoleの公式条件](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/serial-console-linux)も確認します。

生成秘密は端末の`.local/<environment>/secrets/management-serial-credential.json`に保持します。POSIXではディレクトリ700・ファイル600、Windowsでは実DACLを検査・保護し、既存の共有ACLを黙って書き換えません。パスワードをparams/config、通常ログ、チャットへ転載せず、接続時だけ保護ファイルから非公開で参照します。構築成功後の`boundVmId`と秘密世代はVM個体との対応確認用であり、ログイン成功を示す値ではありません。

接続時はAzureポータルにサインインし、基盤の配備記録と同じ管理VMの「Serial console（シリアルコンソール）」を開きます。ログインプロンプトを確認して、同じ秘密ファイルの`adminUsername`と`password`を入力します。まず`id`・`pwd`など状態を変えない操作でTTYを確認し、作業後はローカルセッションからログアウトします。既存VMで手動設定したパスワードを使っている場合は、その運用秘密を使い、未結び付けの初期生成ファイルから現在のパスワードを推測しません。

同じ未作成VMの初期再試行ではpendingの同じ秘密を使います。初期化完了後に同名VMを撤去し、新規構築するときは前回の秘密を保護archiveへ残して新しい秘密を作ります。元の初期作成証跡を照合できないVMは、初期認証を再設定しません。部分失敗でVMだけ作成済みになった場合は、保護stateに保存した元404・基盤の配備入力の世代と、所有する基盤配備と管理VMの子配備の同世代・VM UUID出力を先に照合します。生成ARM入力を回収済みでも元証跡が残っていれば照合できますが、証跡なしで現在のVMへ結び付け直しません。guestの初期化要求が記録された後の回復ではパスワードを再送せず、元の資格情報によるlogin PAM認証を最大1回に制限します。完了済みの世代は再設定せず、その後の手動変更を保持します。

Serialの接続・ローカルログイン・TTY操作と、SSH鍵認証が維持されていることを別々に実確認します。Managed Run Commandの保護入力、Ubuntuのローカル認証とPAM、Serialログインはそれぞれ実環境で確認します。PAM確認は認証ログ・ロックアウト状態へ影響し、SerialのWebSocket／TTY接続とは別の確認です。既存利用者の有無も確認してから接続します。
