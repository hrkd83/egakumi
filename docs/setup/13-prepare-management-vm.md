# 13. ローカルPCでアプリ配備を準備する

前：[12. Graph 用アプリと APIM の本人接続](12-entra-graph.md) · [README](../../README.md#新規クローンから構築する) · 次：[14. Foundry モデルの個別配備](14-deploy-foundry.md)

第01章から使っているPCで、Foundry、Gateway、Portalの配備に備えます。**初期構築では管理VMへのファイル転送は不要です。** 運用に移行した環境の更新は、[管理VMから配備する](../operations/management-vm-access.md#管理-vm-から配備する)から始めてください。

従来の手順で構築を中断した場合は、[移行時の引き継ぎ](#existing-handoff)を先に確認します。

## 13-1. 配備先と接続経路を確認する

[第05章の環境変数](05-build-infra.md#5-1-実行フォルダと入力を確認する)を確認し、作業PCのリポジトリ直下で操作します。Azure CLI でログインする本人が、対象環境に配備でき、構築時に指定したEntra DBAグループに所属していることを確認します。

| 経路 | 配備前に確認すること |
| --- | --- |
| 初期構築中の作業PCからSQLに直接接続 | [第05章の一時許可](05-build-infra.md#construction-access)の `status` で対象を照合します。許可した一覧にない出口に切り替わった場合は、`close` で回収してから[送信元の指定](../operations/construction-access.md#source-ips)を確認します。中断時に閉じた場合は `open` の計画を確認してから再度許可します。 |
| 既に非公開経路のある作業PC、運用中の管理VM | SQLの標準FQDNが、`state/latest.json` の `outputs.gatewayFoundation.sqlPrivateEndpointId` が示すPrivate EndpointのNICのIPに解決されることを確認します。構築用の一時許可は使いません。 |

どちらの経路でも標準FQDN、TCP 1433、TLSの証明書検証、Entraの本人認証を使います。アプリとジョブはPrivate Endpointで接続します。 [共有SQLの接続方式](../reference/architecture/sql-connectivity.md)

## 13-2. 配備ツールを確認する

| 用途 | 用意するもの | 確認 |
| --- | --- | --- |
| Azure の管理とコンパイル | Azure CLI、Bicep CLI | `az version`、`az bicep version`。`BICEP_CLI` を指定する場合は、その実行ファイルのバージョンも確認 |
| 配備スクリプトと Windows ACL | Python 3.11 以上、PowerShell 7.2 以上 | `python --version`、`pwsh --version` |
| SQL 接続 | 配備に使う Python の `pyodbc`、同じアーキテクチャの Microsoft ODBC Driver 18 for SQL Server | 下記の Python コマンド |
| 配備資材と一時ビルド VM | Git 2.37 以上、確認済みのチェックアウト、OpenSSH の `ssh-keygen` | `git --version`、`git rev-parse HEAD`、`git status --short`、`Get-Command ssh-keygen` |

配備に使うPythonで次の確認コマンドを実行し、終了コード `0` を確認します。POSIXでは `python` を `python3` に読み替えます。構築用CLIも `-I` を指定するため、`pyodbc` は配備用の仮想環境など、分離モードでも参照できる場所に導入します。

```powershell
python -I -B -c "import pyodbc; raise SystemExit(0 if 'ODBC Driver 18 for SQL Server' in pyodbc.drivers() else 1)"
```

## 13-3. 配備入力と記録を引き継ぐ

作業PCの `.local/<environment>/` で次を確認します。ファイルを複製せず、同じ環境の入力と記録を次の章でも使います。

| ファイル | 確認項目 |
| --- | --- |
| `params.local.json` | 対象テナント・サブスクリプション、配備先、[第09〜12章](12-entra-graph.md)で登録したClient ID |
| `state/latest.json` | [第06章](06-verify-infra.md)で確認した基盤の配備結果、対象SQLと両DB |
| `state/credential-provider-federation.json` | [第12章の照合](12-entra-graph.md#12-5-照合担当がentraとapimの設定を確認する)で `entraFederationVerified: true`。準備を先行する場合もGateway反映前に確認 |

再開する場合は、同じ環境の配備・復旧記録を残します。従来の手順で記録が複数の端末に分かれた場合だけ、[移行時の引き継ぎ](#existing-handoff)で現行版を確かめてから作業を再開します。

## 13-4. 配備前確認を行う

DBA本人のAzure CLIセッションでテナント・サブスクリプションを確認し、両方のDBに `dbo` として接続できることを確認します。以下はPowerShellの例です。

```powershell
$env:DEPLOY_PARAMS_FILE = (Resolve-Path -LiteralPath '.local/<environment>/params.local.json').Path
$env:AZURE_LOGGING_ENABLE_LOG_FILE = 'false'
python -I -B scripts/operations/construction_access.py check-sql --config "$env:DEPLOY_PARAMS_FILE"
```

POSIXの場合

```sh
python3 -I -B scripts/operations/construction_access.py check-sql --config "$DEPLOY_PARAMS_FILE"
```

両DBの確認が成功したら、[第14章のFoundryモデル個別配備](14-deploy-foundry.md)へ進みます。接続に失敗した場合は本人の権限、名前解決、経路、[一時許可の状態](../operations/construction-access.md)を確認します。中断時は `close` で一時許可を回収します。

---

<a id="management-tools"></a>

## 補足　運用開始時に管理VMを準備する

以下は、管理VMで初めて作業するときに使います。[第18章で保管した維持管理資料](18-verify-deployment.md#構築記録を保管する)がある場合は、ツールの準備後に[最新版を復元・照合](../operations/maintenance-records.md)し、[配備前確認](#13-4-配備前確認を行う)へ進みます。

手元の端末で[第06章の手順](06-verify-infra.md#verify-infra)で確認した最新の `state/latest.json` と Azure ポータルを照合し、対象環境の管理 VM、稼働状態、VM Agent と Entra ログイン拡張を確認します。Managed Run Command を使うセットアップ担当者は VM に対する実行権限を、配備担当者は Entra RDP、対象環境の配備権限、Entra DBA グループへの所属を確認します。管理 VM の構成と SQL の非公開経路は同じ基盤の配備結果を使います。 [管理経路の確認](06-verify-infra.md#管理経路を確認する) · [担当者本人の接続](../operations/management-vm-access.md#付与と接続)

配備する版と必要なオフライン資材を確定します。第05章の標準 Firewall ルールでは、Azure CLI の MSI 配布先に加え、管理 VM のプライベート IP から GitHub、Microsoft、Python の所定の配布ホストへ HTTPS で接続できます。GitHub からのクローンや `fetch` もこの経路を使います。接続先の異なる承認済み資材は、到達可能な配布元か承認済みのオフライン搬入経路を用意します。 [管理 VM の配備ツール用 Firewall ルール](../reference/architecture/firewall-policy-design.md#rcg-management-tooling--allow-management-tooling)

管理 VM に承認済みの Git for Windows を導入し、[第01章](01-prerequisites.md#1-2-リポジトリをクローンする) に従って配備するリビジョンを確認します。VM から GitHub に接続できない場合は、手元で確認済みのリビジョンを `git bundle` にして承認済みの経路で搬入し、VM 側の Git でクローンします。履歴も含めて公開可能と確認済みのソースだけを対象とし、保護ファイルは維持管理資料から復元します。配備に必要な未コミットの修正がある場合は、その差分も先に確認し、公開可能な版として用意します。

`pyodbc` をオフラインで導入する場合は、Python と Windows のアーキテクチャに合う承認済み wheel を `python -m pip install --no-index '<APPROVED_PYODBC_WHEEL_PATH>'` で導入します。 [Azure CLI の Windows 版](https://learn.microsoft.com/cli/azure/install-azure-cli-windows?pivots=msi) · [Windows 用 ODBC Driver](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server)

### Managed Run Command で Azure CLI の MSI を導入する

セットアップ担当者が手元の端末から、Azure Resource Manager の `virtualMachines/runCommands` 子リソースとして Managed Run Command を作成します。この工程では管理 VM で管理用スクリプトを実行します。配備担当者の Azure CLI サインインと SQL 接続は [配備前確認](#13-4-配備前確認を行う)で行います。以下のスクリプトを手元に保存し、配布元と公開インストーラーの SHA-256 は承認済みのバージョンに対応する値を設定します。 [Windows の Managed Run Command](https://learn.microsoft.com/azure/virtual-machines/windows/run-command-managed)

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

<a id="existing-handoff"></a>

## 補足　移行・復旧時に記録を引き継ぐ

従来の手順で構築を始めた環境は、次の順で移行します。第18章の終了印がない段階では `maintenance_records.py restore` は使えません。

1. 進行中の配備がないことを確認し、各端末の原本を保持します。各端末の `.operations.lock` は他の端末の操作を排他しません。同名のファイルが異なる場合は、Azureの配備履歴と稼働中の対象から現行版を特定します。時刻だけで選んだり、別の端末の `state/` で一括上書きしたりしません。
2. [必要な記録](../operations/maintenance-records.md#保管する記録)を作業PCに集約します。第15章を実施済みなら `state/pii-app-deployment.json` と `state/pii-rest-deployment.json` を確認します。既存のPortal API認証キーを使う場合は `state/portal-api-auth-key.json`、Responses WebSocketが開通済みの場合は `state/pii-websocket-deployment.json` も確認します。開通済みの経路は[第15章の開通手順](15-deploy-gateway.md#6-3-responses-websocket-を開通して試験する)を再実行しても照合のみです。必要な記録がなければ原本の所在を調べ、鍵の再作成や記録の手入力は行いません。
3. 専用ストレージがない場合は、作業PCから新しい資材で[第05章の基盤配備](05-build-infra.md)を再実行します。[第06章の保管先](06-verify-infra.md#維持管理資料の保管先を確認する)で専用ストレージとBlobのPrivate Endpointを確認し、[管理VMとPrivate EndpointのNSG](../operations/network-security-groups.md)で両者の間のTCP 443を照合します。
4. [第12章の認証設定の照合](12-entra-graph.md#12-5-照合担当がentraとapimの設定を確認する)を行います。一致していればEntraアプリの再登録は不要です。[13-1](#13-1-配備先と接続経路を確認する)に戻り、同じ作業PCで第18章の保管と一時許可の終了まで進めます。

管理VMから作業PCへ戻すときは[既存の承認済み経路](#既存の承認済み経路で引き継ぐ)を使います。逆に作業PCから管理VMへ個別に送る場合は、Bastion BasicのRDPで受取人がログインし、Managed Run Commandで次の対象を転送できます。 [Bastionのファイル転送要件](https://learn.microsoft.com/azure/bastion/vm-upload-download-native)

| `-Artifact` / `--artifact` | VM 側の保存先（環境別 `.local/` 配下） | 選ぶ記録 |
| --- | --- | --- |
| `params` | `params.local.json` | 第09〜12章の Client ID と対象環境を照合済みの入力 |
| `foundation` | `state/latest.json` | [第06章](06-verify-infra.md)で照合した[第05章](05-build-infra.md)の最新の基盤配備記録 |
| `foundry` | `state/foundry-deployment.json` | [第14章の配備記録確認](14-deploy-foundry.md#14-3-配備記録を確認して引き継ぐ)で照合した `status: deployed` の記録 |
| `federation` | `state/credential-provider-federation.json` | 第12章 12-5 の実行出力で `status: verified` を確認し、ファイル内で `entraFederationVerified: true` を確認したもの |
| `public-dns` | `state/public-dns.json` | 第18章の公開 DNS の照合も VM で行う場合。公開 TLS の証跡は別途照合する |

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

上記以外の配備・再開記録や、同じ環境の受入証跡も、承認済みの転送経路でファイルを個別に渡し、配備担当者本人が受取先のチェックアウト直下の `.local/<environment>/` に保存します。転送元と保存先のファイル、両側のアクセス権、同一内容であることを照合します。受取先では通常ファイル・ディレクトリを使い、所有者限定の権限を設定してから内容を保存します。既存ファイルと内容が違う場合は、その場で上書きせずどちらが現行の記録か確認します。Azure CLI の認証プロファイルと `.azure/`、ロックファイルは引き継ぎの対象外です。 [リポジトリの保存ルール](../../AGENTS.md#実情報はルートのローカル専用2領域で扱う)

作業後は今回の一時ファイルと権限を回収します。 [管理アクセスの回収](../operations/management-vm-access.md#回収と実環境での確認)
