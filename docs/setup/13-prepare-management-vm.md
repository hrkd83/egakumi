# 13. 管理 VM を配備端末として準備する

前：[12. Graph 用アプリと APIM の本人接続](12-entra-graph.md) · [README](../../README.md#新規クローンから構築する) · 次：[14. Foundry モデルの個別配備](14-deploy-foundry.md)

第05章で配備した Windows 管理 VM を、Gateway と Portal の初回配備に使います。第12章の Entra 作業を待つ間にツール導入と SQL 接続の確認を進められます。第15章のGateway反映前に、第12章の照合結果を含む引き継ぎを完了します。既に承認済みの端末から対象の SQL Private Endpoint に到達できる構成では、その端末で同じ配備前確認を実施できます。 [Windows 管理 VM への接続](../operations/management-vm-access.md)

準備済みの端末で更新を行う場合は、[管理 VM から配備する](../operations/management-vm-access.md#管理-vm-から配備する)から始めます。再開時は既存の入力と記録を照合し、不足している準備だけを行います。

## 13-1. 管理 VM と資材の搬入経路を確認する

手元の端末で[第06章の手順](06-verify-infra.md#verify-infra)で確認した最新の `state/latest.json` と Azure ポータルを照合し、対象環境の管理 VM、稼働状態、VM Agent と Entra ログイン拡張を確認します。セットアップ担当者は VM に対する Managed Run Command の実行権限を、配備担当者は Entra RDP、対象環境の配備権限、Entra DBA グループへの所属を確認します。管理 VM の構成と SQL の非公開経路は同じ基盤の配備結果を使います。 [管理経路の確認](06-verify-infra.md#管理経路を確認する) · [担当者本人の接続](../operations/management-vm-access.md#付与と接続)

配備する版と必要なオフライン資材を確定します。第05章の標準 Firewall ルールでは、Azure CLI の MSI 配布先に加え、管理 VM のプライベート IP から GitHub、Microsoft、Python の所定の配布ホストへ HTTPS で接続できます。GitHub からのクローンや `fetch` もこの経路を使います。接続先の異なる承認済み資材は、到達可能な配布元か承認済みのオフライン搬入経路を用意します。 [管理 VM の配備ツール用 Firewall ルール](../reference/architecture/firewall-policy-design.md#rcg-management-tooling--allow-management-tooling)

保護ファイルは [13-3](#13-3-配備入力と記録を引き継ぐ) の Managed Run Command を使って引き継げます。この方式では Bastion Basic の RDP で受取人がログインし、Azure の管理 API で暗号文を送ります。 [Bastion のファイル転送要件](https://learn.microsoft.com/azure/bastion/vm-upload-download-native)

## 13-2. 管理 VM に配備ツールを導入する

| 用途 | 用意するもの | 確認 |
| --- | --- | --- |
| Azure の管理とコンパイル | Azure CLI、Bicep CLI | `az version`、`az bicep version`。`BICEP_CLI` を指定する場合は、その実行ファイルのバージョンも確認 |
| 配備スクリプトと Windows ACL | Python 3.11 以上、PowerShell 7.2 以上 | `python --version`、`pwsh --version` |
| SQL 接続 | 配備に使う Python の `pyodbc`、同じアーキテクチャの Microsoft ODBC Driver 18 for SQL Server | 下記の Python コマンド |
| 配備資材と一時ビルド VM | Git 2.37 以上、確認済みのチェックアウト、OpenSSH の `ssh-keygen` | `git --version`、`git rev-parse HEAD`、`git status --short`、`Get-Command ssh-keygen` |

管理 VM に承認済みの Git for Windows を導入し、[第01章](01-prerequisites.md#1-2-リポジトリをクローンする) に従って配備するリビジョンを確認します。VM から GitHub に接続できない場合は、手元で確認済みのリビジョンを `git bundle` にして承認済みの経路で搬入し、VM 側の Git でクローンします。履歴も含めて公開可能と確認済みのソースだけを対象とし、保護ファイルは 13-3 の手順で個別に引き継ぎます。配備に必要な未コミットの修正がある場合は、その差分も先に確認し、公開可能な版として用意します。

`pyodbc` をオフラインで導入する場合は、Python と Windows のアーキテクチャに合う承認済み wheel を `python -m pip install --no-index '<APPROVED_PYODBC_WHEEL_PATH>'` で導入します。 [Azure CLI の Windows 版](https://learn.microsoft.com/cli/azure/install-azure-cli-windows?pivots=msi) · [Windows 用 ODBC Driver](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server)

### Managed Run Command で Azure CLI の MSI を導入する

セットアップ担当者が手元の端末から、Azure Resource Manager の `virtualMachines/runCommands` 子リソースとして Managed Run Command を作成します。この工程では管理 VM で管理用スクリプトを実行します。配備担当者の Azure CLI サインインと SQL 接続は 13-4 で行います。以下のスクリプトを手元に保存し、配布元と公開インストーラーの SHA-256 は承認済みのバージョンに対応する値を設定します。 [Windows の Managed Run Command](https://learn.microsoft.com/azure/virtual-machines/windows/run-command-managed)

```powershell
$ErrorActionPreference = 'Stop'
$packageUri = 'https://<APPROVED_AZURE_CLI_MSI_URL>'
$expectedHash = '<APPROVED_PUBLIC_INSTALLER_SHA256>'
$packagePath = Join-Path ([IO.Path]::GetTempPath()) ("azure-cli-{0}.msi" -f [guid]::NewGuid())

try {
    if ($expectedHash -notmatch '^[0-9a-fA-F]{64}$') {
        throw 'Set the approved public installer SHA-256 before downloading.'
    }
    Invoke-WebRequest -Uri $packageUri -OutFile $packagePath -UseBasicParsing
    $signature = Get-AuthenticodeSignature -LiteralPath $packagePath
    if ($signature.Status -ne 'Valid' -or (Get-FileHash -LiteralPath $packagePath).Hash -ne $expectedHash) {
        throw 'Installer signature or SHA-256 verification failed.'
    }
    $result = Start-Process -FilePath 'msiexec.exe' `
        -ArgumentList "/i `"$packagePath`" /quiet /norestart" -Wait -PassThru -WindowStyle Hidden
    if ($result.ExitCode -eq 3010) {
        Write-Output 'Azure CLI installation requires an approved restart.'
    } elseif ($result.ExitCode -eq 0) {
        Write-Output 'Azure CLI installation completed.'
    } else {
        throw "Azure CLI installation failed with exit code $($result.ExitCode)."
    }
} finally {
    if (Test-Path -LiteralPath $packagePath -PathType Leaf) {
        Remove-Item -LiteralPath $packagePath
    }
}
```

手元の PowerShell で、対象 VM のリソース ID とリージョンを最新の基盤配備記録と照合します。スクリプトのパスと、一時の JSON を新規保存する手元の環境別 `generated/` のパスを指定します。初回に使うコマンド名は、対象 VM の既存コマンドと重複しないものを選びます。以下の例では実行状態、終了コード、インストーラーの確認メッセージを表示します。

```powershell
$vmId = '<AZURE_MANAGEMENT_VM_RESOURCE_ID>'
$commandName = 'prepare-deployment-azure-cli'
$scriptPath = '<APPROVED_BOOTSTRAP_SCRIPT_PATH>'
$requestPath = '<LOCAL_ENVIRONMENT_GENERATED_DIRECTORY>/prepare-deployment-azure-cli.json'
$commandUri = "https://management.azure.com${vmId}/runCommands/${commandName}?api-version=2024-07-01"

New-Item -ItemType File -Path $requestPath -ErrorAction Stop | Out-Null
@{
    location = '<AZURE_MANAGEMENT_VM_REGION>'
    properties = @{
        source = @{ script = Get-Content -Raw -LiteralPath $scriptPath -ErrorAction Stop }
        asyncExecution = $false
        timeoutInSeconds = 1800
        treatFailureAsDeploymentFailure = $true
    }
} | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $requestPath -Encoding utf8 -ErrorAction Stop

az rest --method put --uri $commandUri --body "@$requestPath" --output none
if ($LASTEXITCODE -ne 0) { throw 'Managed Run Command submission failed.' }
az rest --method get --uri "${commandUri}&%24expand=instanceView" `
    --query 'properties.instanceView.{state:executionState,code:exitCode,message:output}' --output json
```

実行中は `GET` で状態を確認し、完了時に `Succeeded` と終了コード `0` を照合します。再起動が必要というメッセージが出た場合は、調整してから再起動・再接続します。ほかのツールも、版と署名または配布時のハッシュを照合して導入します。セットアップ後は、配備担当者本人の新しい Windows セッションで各バージョンを確認します。照合後に今回の Run Command と作成した一時 JSON を回収します。

```powershell
python -B -c "import pyodbc; raise SystemExit(0 if 'ODBC Driver 18 for SQL Server' in pyodbc.drivers() else 1)"
```

## 13-3. 配備入力と記録を引き継ぐ

手元のチェックアウトと同じ配備対象のファイルを指定します。元のファイルは保持し、引き継ぎ中に同じ環境へ配備・state 書き込みを行う端末は一つに決めます。各端末の `.operations.lock` は、もう一方の端末の操作を排他しません。

| `-Artifact` / `--artifact` | VM 側の保存先（環境別 `.local/` 配下） | 選ぶ記録 |
| --- | --- | --- |
| `params` | `params.local.json` | 第09〜12章の Client ID と対象環境を照合済みの入力 |
| `foundation` | `state/latest.json` | [第08章の手動待機](08-notification-delivery.md#notification-standby)への切替後に照合した[第05章](05-build-infra.md)の最新の基盤配備記録 |
| `foundry` | `state/foundry-deployment.json` | [第14章の配備記録確認](14-deploy-foundry.md#14-3-配備記録を確認して引き継ぐ)で照合した `status: deployed` の記録。手元で配備した場合は、この手順で管理 VM へ引き継ぐ |
| `federation` | `state/credential-provider-federation.json` | 第12章 12-5 の実行出力で `status: verified` を確認し、ファイル内で `entraFederationVerified: true` を確認したもの。準備を先行する場合は 12-5 の完了時に引き継ぐ |
| `public-dns` | `state/public-dns.json` | 第17章の公開 DNS の照合も VM で行う場合。公開 TLS の証跡は別途照合する |

初回配備を再試行する場合は、その工程の再開に使う既存の配備・回復記録を確認します。例えば既存の Portal API 認証キーを再利用する構成では `state/portal-api-auth-key.json` も引き継ぎます。

### Managed Run Command で指定したファイルを送る

転送は 512 KiB 以下の JSON を1件ずつ行います。手元と VM の両方にこの手順に対応する同じ版のチェックアウト、Python 3.11 以上、PowerShell 7.2 以上が必要です。手元の Azure CLI は対象のサブスクリプションにサインインし、対象 VM の Run Command を作成・確認・削除できる権限を使います。送信元の params と基盤配備記録が指す管理 VM に送信します。

1. 配備担当者本人で対象 VM に RDP 接続し、リポジトリ直下の PowerShell から下記の受信コマンドを起動します。表示された招待文字列を、認証済みの本人セッションから手元の送信担当者に直接渡します。この文字列に受信用の公開鍵が含まれるため、受取人と操作中の VM が意図した相手であることを照合します。

   ```powershell
   pwsh -NoProfile -File scripts/setup/Receive-ManagementVmHandoff.ps1 `
       -Environment '<environment>' -Artifact params
   ```

2. 手元の同じ版のリポジトリから下記を起動し、表示された入力欄に招待文字列を貼り付けます。`<environment>` と `params` は受信側の指定と一致させます。ファイルごとに受信コマンドを起動し、新しい招待文字列を使います。

   ```powershell
   python -I -B scripts/setup/send_management_vm_handoff.py --environment '<environment>' --artifact params
   ```

3. 受信側の保存成功と送信側の一時 Run Command 回収を確認します。受信側は本人セッションで復号し、所有者限定 ACL を確認してから保存します。同じ内容が既にあれば再利用し、内容が異なれば停止します。Azure の管理 API と VM Agent に渡すスクリプトには暗号文が含まれます。暗号化鍵のうち復号に使う鍵は受信プロセス内に保持し、受信終了時に破棄します。 [Managed Run Command](https://learn.microsoft.com/azure/virtual-machines/windows/run-command-managed)

初回は受信・送信の両コマンドで `params` を `probe` に置き換えます。固定の合成 JSON が復号できることと、Run Command が回収されることを確認します。この操作で VM に配備ファイルは保存されません。VM 側で `Handoff probe completed.`、手元側で `Synthetic handoff acknowledged and temporary Run Command removed.` を確認してから、保護ファイルを送信します。

送信側が回収を確認できなかった場合は、表示されたコマンド名を保護された作業記録に控え、対象 VM の Run Command 一覧で今回分の実行結果と残存を確認します。受信側に保存済みなら、既存ファイルを保持して内容を照合します。再送には新しい受信セッションを使います。

### 既存の承認済み経路で引き継ぐ

上の Managed Run Command の手順は手元から管理 VM への転送に使います。管理 VM から手元へ配備記録を戻す場合は、逆方向の転送が承認されている経路を確認し、同じ環境の保護領域へ必要なファイルだけを個別に戻します。

上記以外の配備・再開記録や、同じ環境の受入証跡は、承認済みの転送経路でファイルを個別に渡し、配備担当者本人が VM のチェックアウト直下の `.local/<environment>/` に保存します。転送元と保存先のファイル、両側のアクセス権、同一内容であることを照合します。VM 側では通常ファイル・ディレクトリを使い、所有者限定の ACL を設定してから内容を保存します。既存ファイルと内容が違う場合は、その場で上書きせずどちらが現行の記録か確認します。Azure CLI の認証プロファイルと `.azure/`、ロックファイルは引き継ぎの対象外です。 [リポジトリの保存ルール](../../AGENTS.md#実情報はルートのローカル専用2領域で扱う)

## 13-4. 配備前確認を行う

管理 VM の配備担当者本人のセッションで、承認済みのテナント・サブスクリプションに Azure CLI でサインインします。SQL の標準 FQDN の名前解決結果を、`state/latest.json` の `outputs.gatewayFoundation.sqlPrivateEndpointId` が指す Private Endpoint の NIC のアドレスに照合します。TCP 1433 到達と TLS 検証付きの本人接続は、下記の読み取りで確認します。確認結果を保存する場合は同じ環境の保護領域を使います。 [共有 SQL の接続方式](../reference/architecture/sql-connectivity.md)

VM のリポジトリ直下で、引き継いだ `.local/<environment>/params.local.json` を `DEPLOY_PARAMS_FILE` に指定します。以下は所有者限定 ACL と配備先を照合し、対象の両 DB に `dbo` で接続できるかを確認する例です。SQL の操作は `SELECT` だけです。

```powershell
$env:DEPLOY_PARAMS_FILE = (Resolve-Path -LiteralPath '.local/<environment>/params.local.json').Path
$env:AZURE_LOGGING_ENABLE_LOG_FILE = 'false'

@'
from contextlib import closing
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd() / 'scripts'))
from deployment.helpers.paths import LocalPaths, REPOSITORY
from deployment.helpers.private_permissions import check_private_permissions
from deployment.helpers.sql_migration import dba_connection, target
from deployment.lifecycle import ArmTransport
from operations.common import OperationContext

config_path = Path(os.environ['DEPLOY_PARAMS_FILE'])
workspace = LocalPaths(REPOSITORY, config_path.parent.name)
if workspace.checked(config_path) != workspace.params:
    raise SystemExit('Select the protected params.local.json in this checkout.')
check_private_permissions(workspace.root.parent, directory=True)
check_private_permissions(workspace.root, directory=True)
check_private_permissions(workspace.checked(workspace.state), directory=True)
check_private_permissions(config_path)
check_private_permissions(workspace.checked(workspace.state / 'latest.json'))

context = OperationContext.load(config_path)
transport = ArmTransport(context.config)
for component in ('gateway', 'portal'):
    selected = target(context.config, component, transport)
    with dba_connection(context.config, selected) as connection, closing(connection.cursor()) as cursor:
        cursor.execute('SELECT DB_NAME(), USER_NAME()')
        row = cursor.fetchone()
        if row is None or tuple(row) != (selected.database, 'dbo'):
            raise SystemExit(f'{component}: expected DBA connection was not verified.')
    print(f'{component}: DBA connection verified.')
'@ | python -I -B -
```

VM の配備ツール、保護入力と基盤の配備記録、および両方の SQL 接続を確認したら、[第14章のFoundryモデル個別配備](14-deploy-foundry.md)に進みます。Foundry の配備記録を引き継いでから、第15・16章でそれぞれの計画を確認します。Gateway の反映には、第12章 12-5 の照合済み記録も必要です。

管理VMでの作業を終えるたびに、[13-3の既存の承認済み経路](#既存の承認済み経路で引き継ぐ)で、新規・更新した配備記録、復旧に必要な記録、受入証跡をローカルPCの同じ環境の保護領域へ戻します。両端末で内容とアクセス権を照合してから、今回の一時ファイルと一時権限を回収します。長期の受入試験中も、作業の合間に一時権限を残しません。構築の最後に[両端末の構築記録を保管](17-verify-deployment.md#構築記録を保管する)します。 [管理アクセスの回収](../operations/management-vm-access.md#回収と実環境での確認)
