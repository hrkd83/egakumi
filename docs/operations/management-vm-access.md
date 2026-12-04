# 管理VMに保守担当者本人で接続する

管理 VM はプライベート IP で稼働し、Linux の Microsoft Entra SSH 拡張とシステム割り当てマネージド ID で本人の SSH ログインを認可します。独立 VNet では、端末の Azure CLI から [第05章](../setup/05-build-infra.md#管理経路を確認する)で配備した Bastion Standard を経由します。VM ログイン権限、SSH の通信許可、ゲスト OS の保守グループ所属は作業時間に限定します。

## 事前確認

- 保守申請で、対象のテナント・サブスクリプション・管理VM、担当者本人の対象テナント内Object ID、開始・終了予定、使用する接続経路、必要な操作と対象資源を照合します。付与と回収の担当者を決め、記録は保護領域で管理します。
- 対象 VM のリソース ID とプライベート IP、Bastion の名前とリソースグループを確認します。標準経路では、第04章の `management.bastionAllowedSourceCidrs` に作業端末の Azure CLI が使う承認済み出口が含まれ、第05章の配備で反映されていることを確認します。企業の管理経路では踏み台や接続済みハブから管理 VM までの往復経路を確認します。 [第04章の構築入力](../setup/04-params.md) · [企業の踏み台への切替](../tips/management-jump-host.md)
- 作業時にネットワーク担当が、管理 VM サブネットの NSG へ受信許可を追加します。標準経路の送信元は所定の `AzureBastionSubnet` の CIDR、企業経路の送信元は NSG が実際に受け取る承認済み CIDR です。宛先は対象 VM のプライベート IP の `/32`、宛先ポートは TCP 22、優先度は既存の規則と重複せず終端拒否より前を指定します。規則名、範囲、期限、回収担当者を保護記録に控えます。保守と `azd up` の実行を分けます。
- ゲストの `AADSSHLoginForLinux` 拡張が正常であることを確認します。VM からは、システム割り当て ID の IMDS、Entra の認証・RBAC 照合エンドポイント、SSH 拡張のパッケージ取得先へ到達できる必要があります。 [Entra SSH の前提](https://learn.microsoft.com/en-us/entra/identity/devices/howto-vm-sign-in-azure-ad-linux)
- 組織が承認した Windows 作業端末に Azure CLI と OpenSSH クライアントを用意します。Azure CLI の `ssh` 拡張と、Bastion を使う場合は `bastion` 拡張を、以下のコマンドで用意します。準拠またはハイブリッド参加デバイスを求める条件付きアクセスでは、承認済み Windows 端末上の Azure CLI を使用します。 [Bastion のネイティブ接続](https://learn.microsoft.com/en-us/azure/bastion/native-client) · [Entra SSH の条件付きアクセス](https://learn.microsoft.com/en-us/entra/identity/devices/howto-vm-sign-in-azure-ad-linux#enforce-conditional-access-policies)

  ```powershell
  az extension add --name ssh --upgrade
  az extension add --name bastion --upgrade
  ```

- Bastion では対象 VM、NIC、Bastion リソースの読み取り権限が必要です。既存権限で不足する場合は、必要な対象に `Reader` を付与します。ピアリング先の Bastion を使う場合は対象 VNet の読み取りも確認します。 [Bastion の Entra 認証要件](https://learn.microsoft.com/en-us/azure/bastion/bastion-entra-id-authentication)
- 組織が PIM を採用している場合は、管理 VM スコープで `Virtual Machine User Login` の適格な割り当てを用意し、担当者が作業時に有効化します。PIM は Azure のロールを管理します。NSG の SSH 許可とゲストの `core-maintenance` 所属には、それぞれ作業時間と回収担当を設定します。 [Azure リソースの PIM ロールを割り当てる](https://learn.microsoft.com/en-us/entra/id-governance/privileged-identity-management/pim-resource-roles-assign-roles)

## 付与と接続

1. 作業用の TCP 22 許可を設定します。企業のプライベート経路を使う場合、Windows 端末からは PowerShell の `Test-NetConnection -ComputerName '<MANAGEMENT_VM_PRIVATE_IP>' -Port 22` で到達性を確認できます。IAM の「アクセスの確認」でグループ経由や上位スコープから継承した VM ログイン権限も照合し、作業用ロールを有効化する前の認可を確認します。
2. PIM を利用する担当者は、対象 VM の `Virtual Machine User Login` を必要な作業時間に合わせて有効化します。手動で付与する場合は、権限管理者が同じロールを対象 VM のスコープに限定して付与し、割り当て ID と回収予定時刻を保護された保守記録に控えます。 [PIM ロールの有効化](https://learn.microsoft.com/en-us/entra/id-governance/privileged-identity-management/pim-resource-roles-activate-your-roles) · [Azure CLI での RBAC 割り当て](https://learn.microsoft.com/en-us/azure/role-based-access-control/role-assignments-cli)

   ```text
   az role assignment create --assignee-object-id '<OPERATOR_OBJECT_ID_IN_AZURE_TENANT>' --assignee-principal-type User --role 'Virtual Machine User Login' --scope '<MANAGEMENT_VM_RESOURCE_ID>' --query id --output tsv
   ```

3. 担当者本人のアカウントで Azure CLI にサインインします。ロール変更の反映を待ち、必要に応じて再サインインします。標準経路では対象 VM をリソース ID で指定し、Bastion 経由で接続します。 [Bastion の Entra SSH](https://learn.microsoft.com/en-us/azure/bastion/bastion-entra-id-authentication#connect-using-entra-id-authentication) · [RBAC の反映と再サインイン](https://learn.microsoft.com/en-us/azure/role-based-access-control/troubleshooting#symptom---role-assignment-changes-are-not-being-detected)

   ```powershell
   az login --tenant '<AZURE_TENANT_ID>'
   az network bastion ssh --subscription '<AZURE_SUBSCRIPTION_ID>' --name '<BASTION_NAME>' --resource-group '<BASTION_RESOURCE_GROUP>' --target-resource-id '<MANAGEMENT_VM_RESOURCE_ID>' --auth-type AAD
   ```

   企業の承認済みプライベート経路を使う場合は、サインイン後に次のコマンドで接続します。 [プライベート IP を使う `az ssh vm`](https://learn.microsoft.com/en-us/cli/azure/ssh#az-ssh-vm)

   ```powershell
   az ssh vm --ip '<MANAGEMENT_VM_PRIVATE_IP>'
   ```

   Bastion をブラウザーから使う場合は、Azure ポータルの対象管理 VM から **接続 → Bastion → SSH → Microsoft Entra ID** を選びます。

4. 最初のSSH内で`id -un`を実行し、VM上の本人のLinuxユーザー名を確認します。保守クライアントを使う場合は、OS管理者が照合した本人のLinuxユーザーを`core-maintenance`グループに作業時間中だけ登録します。担当者はSSHへ再接続して`id -nG`でグループを確認します。OS管理者は`getent passwd '<OPERATOR_LINUX_USER>'`で照合してから、以下のコマンドで登録できます。対象資源の一時権限、ゲスト内での本人認証、SQL保守は[管理VMの保守操作](management-client.md#管理vmから保守データを取得する)を参照します。

   ```bash
   sudo gpasswd --add '<OPERATOR_LINUX_USER>' core-maintenance
   ```

## 回収と実環境での確認

1. 担当者は保守クライアントやSQLの処理を終了します。SQL接続の残りがあれば、SQL管理者が対象セッションを確認して終了します。SQL利用者を作成した場合は、SQL管理者が今回分を回収し、担当者はSSH接続を保った状態で新規のSQL接続が拒否されることを確認します。保守対象のAzure RBACでも今回分を回収し、その資源への新規操作の拒否を確認します。
2. 担当者はゲスト内の Azure CLI でサインアウトし、SSH からログアウトします。残った対象セッションは OS 管理者が終了を確認します。OS 管理者は今回追加した保守グループ所属を回収します。PIM で有効化したロールは無効化し、手動で付与した場合は権限管理者が保護記録に控えた今回の割り当て ID を削除します。

   ```text
   az role assignment delete --ids '<CREATED_ROLE_ASSIGNMENT_ID>'
   ```

   ```bash
   sudo gpasswd --delete '<OPERATOR_LINUX_USER>' core-maintenance
   ```

3. TCP 到達を保った状態で、権限の回収が反映された後の新規 Entra SSH 接続が拒否されることを確認します。続けてネットワーク担当が今回の TCP 22 許可を回収し、管理 VM への新規接続を閉じたことを確認します。Bastion は次回の作業に使用します。付与前、保守中、回収後の結果を保護された報告に記録します。

4. SSHの有効設定を担当者のログイン名とローカル復旧管理者名それぞれで確認します。OpenSSHは既定でホーム内の公開鍵ファイルを参照し、一致した場合はEntra拡張の認証コマンドへ進みません。担当者が管理できるローカル公開鍵でログインできる構成では、Azure RBACを削除してもすべての認証経路の回収を確認できません。新規環境で担当者の代替認証の拒否と、復旧管理者の鍵・Serial Consoleを個別に確認します。 [OpenSSHの設定仕様](https://github.com/openssh/openssh-portable/blob/master/sshd_config.5)

空環境から構築した構成では、証明書の無人処理用IDを[専用ACA Job](certificate-jobs.md)へ割り当てます。管理VMで一時的なイメージビルド権限を使う時間帯は、通常のSSH保守と重ねません。

## 復旧時のファイル転送

承認済みの復旧作業で SCP が必要な場合は、Bastion のネイティブトンネル経由で `management.adminUsername` と対応する復旧用 SSH 鍵を使います。この認証は Entra の `Virtual Machine User Login` ロールの対象外です。作業の終了時は SCP とトンネルを閉じ、作業用の SSH 許可を回収します。 [Bastion のファイル転送手順](https://learn.microsoft.com/en-us/azure/bastion/vm-upload-download-native)

## 復旧時のSerial Console

Serial Consoleは復旧時に使います。承認された担当者に`Virtual Machine Contributor`か相当の権限があり、VMのブート診断が有効であることを確認します。カスタムのブート診断ストレージを導入した場合は、そのストレージへの要件も確認します。復旧用パスワードやSSH鍵は通常の権限付与に含めません。 [Linux Serial Consoleの公式条件](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/serial-console-linux)

### Serial Consoleのローカル認証を準備する

初期構築は`management.adminUsername`へローカル認証用パスワードを設定し、SSHのパスワード認証無効と公開鍵を維持します。このパスワードはSerial専用の認可機能ではなく、VM内のローカル認証にも使えます。Serial Consoleへ接続する人間には、Azure側の接続権限・サービス条件と、VM内のユーザー名／パスワードの両方が必要です。[Linux Serial Consoleの公式条件](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/linux/serial-console-linux)も確認します。

生成秘密は端末の`.local/<environment>/secrets/management-serial-credential.json`に保持します。POSIXではディレクトリ700・ファイル600、Windowsでは実DACLを検査・保護し、既存の共有ACLを黙って書き換えません。パスワードをparams/config、通常ログ、チャットへ転載せず、接続時だけ保護ファイルから非公開で参照します。構築成功後の`boundVmId`と秘密世代はVM個体との対応確認用であり、ログイン成功を示す値ではありません。

接続時はAzureポータルにサインインし、基盤の配備記録と同じ管理VMの「Serial console（シリアルコンソール）」を開きます。ログインプロンプトを確認して、同じ秘密ファイルの`adminUsername`と`password`を入力します。まず`id`・`pwd`など状態を変えない操作でTTYを確認し、作業後はローカルセッションからログアウトします。既存VMで手動設定したパスワードを使っている場合は、その運用秘密を使い、未結び付けの初期生成ファイルから現在のパスワードを推測しません。

同じ未作成VMの初期再試行ではpendingの同じ秘密を使います。初期化完了後に同名VMを撤去し、新規構築するときは前回の秘密を保護archiveへ残して新しい秘密を作ります。元の初期作成証跡を照合できないVMは、初期認証を再設定しません。部分失敗でVMだけ作成済みになった場合は、保護stateに保存した元404・基盤の配備入力の世代と、所有する基盤配備と管理VMの子配備の同世代・VM UUID出力を先に照合します。生成ARM入力を回収済みでも元証跡が残っていれば照合できますが、証跡なしで現在のVMへ結び付け直しません。guestの初期化要求が記録された後の回復ではパスワードを再送せず、元の資格情報によるlogin PAM認証を最大1回に制限します。完了済みの世代は再設定せず、その後の手動変更を保持します。

Serialの接続・ローカルログイン・TTY操作と、SSH鍵認証が維持されていることを別々に実確認します。Managed Run Commandの保護入力、Ubuntuのローカル認証とPAM、Serialログインはそれぞれ実環境で確認します。PAM確認は認証ログ・ロックアウト状態へ影響し、SerialのWebSocket／TTY接続とは別の確認です。既存利用者の有無も確認してから接続します。
