# 01. 事前準備

[READMEへ戻る](../../README.md) · 次：[02. 公開DNSの準備](02-public-dns.md)

構築に使う端末とクローンを用意し、担当者・権限と導入先の設定を確認します。環境別のローカル保存先を用意し、paramsのひな型を作成します。標準資材の独立VNetと公開入口・外向き通信・Private Endpointの経路は、標準構成の通信要件を参照してください。 [標準構成の通信要件](../reference/architecture/network-communication-requirements.md)

## 1-1. 実行する端末を用意する

初期構築の配備と記録の更新は、第18章まで同じローカルPCの一つのチェックアウトで行います。作業PCからSQL Private Endpointへ到達できない場合は、第05章の手順で必要な期間だけSQLへの一時アクセスを許可し、第18章の冒頭で閉鎖を確認します。組織がSQLの一時許可を認めない場合は、最初からSQL Private Endpointへ接続できる承認済み端末を使います。 [構築用の一時アクセス](../operations/construction-access.md)

作業PCが複数の出口を使う場合は、ネットワーク担当者とSQL・HTTPSの出口を確認し、[第04章](04-params.md#construction-sources)の `constructionAccess.sourceIps` に共通の一覧を指定できます。省略時はSQLとHTTPSの送信元を別々に自動検出します。HTTPSを自動検出する場合だけ、送信元の確認にLog Analyticsの `StorageBlobLogs` を検索する権限が必要です。 [自動検出と送信元の指定](../operations/construction-access.md#source-ips)

第05章で作成する維持管理資料専用のAzure Blob Storageへ、第18章で構築記録を保管します。構築担当者と運用担当者の本人確認・アクセス権の付与と回収を担当する人を決めます。 [維持管理資料の世代管理](../operations/maintenance-records.md)

**作業PCから専用Blobの公開経路を使えることが前提です。** SQLへの接続方式にかかわらず、専用Blobの標準ホスト名が作業PCから公開IPに解決され、HTTPSで到達できる経路が必要です。専用BlobのPrivate Endpointは管理VM専用です。社内DNSが常にこのPrivate EndpointのIPを返す場合は第18章の一時許可を使えないため、事前にネットワーク担当者と承認済みの構築経路を確認してください。

WindowsではPowerShell 7の `pwsh` とWindows版のAzure CLI・Azure Developer CLI・Pythonを使います。macOS・Linux・WSLではPOSIX `sh` を使います。条件付きアクセスでLinux上のサインインが許可されない場合は、会社の承認済みWindows端末から基盤を配備します。 [Azure Developer CLIのOS別フック](https://learn.microsoft.com/azure/developer/azure-developer-cli/azd-schema#hook-definition)

PowerShellで以降のPOSIX例を読む場合、`export NAME='値'` は `$env:NAME = '値'`、`$NAME` は `$env:NAME`、`python3` は `python` に読み替えます。インターネットへ接続し、GitHub、Microsoftのログイン／Azure管理API、ツール・PowerShellモジュールの配布元へ到達できる必要があります。

WSLでWindowsドライブ（`/mnt/c`等）にあるcloneを使う場合は、DrvFSの`metadata`を有効にし、`chmod`でディレクトリー700・秘密ファイル600を保存できる状態にします。既存の`.local/<environment>/secrets/`も700にします。`wsl.conf`の変更は対象ディストリビューションの再起動後に反映されます。[WSLのファイル権限](https://learn.microsoft.com/windows/wsl/file-permissions)・[マウント設定](https://learn.microsoft.com/windows/wsl/wsl-config#automount-options)

POSIXでは、実際に使うcloneの中で合成データだけの一時ディレクトリーとファイルを作り、`chmod 700`・`chmod 600`の後に`stat -c '%a'`でそれぞれの権限を確認し、確認用のデータを削除します。Windows側からアクセスできる範囲は、保存先のWindowsアクセス権でも確認します。

Linux用スクリプトの改行は`.gitattributes`でLFを指定しています。

| ツール | 用途・条件 | 確認コマンド | 導入案内 |
| --- | --- | --- | --- |
| Git 2.37以上 | クローン・公開前の履歴検査 | `git --version` | [Git](https://git-scm.com/downloads) |
| Python | 3.11以上。通常のup/downには試験用package不要 | `python3 --version` | [Python](https://www.python.org/downloads/) |
| Azure CLI | Azure管理操作 | `az version` | [Microsoft](https://learn.microsoft.com/cli/azure/install-azure-cli) |
| Azure Developer CLI | 1.33以上。up/down・環境管理 | `azd version` | [Microsoft](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd) |
| Bicep CLI | 名前計算・テンプレートのコンパイル | `az bicep version` | [Microsoft](https://learn.microsoft.com/azure/azure-resource-manager/bicep/install) |
| PowerShell | 7.2以上。監視設定に使用 | `pwsh -NoProfile -Command '$PSVersionTable.PSVersion.ToString()'` | [Microsoft](https://learn.microsoft.com/powershell/scripting/install/installing-powershell) |
| OpenSSH | 一時Linuxワーカー作成用の鍵生成 | Windowsは `Get-Command ssh-keygen`、POSIXは `command -v ssh-keygen` | OSのOpenSSHを導入 |
| Microsoft ODBC Driver 18 for SQL Server、`pyodbc` | 第05章のSQL一時許可と第13章以降のDBA本人接続 | 配備用Pythonでドライバーを確認 | [配備ツールの確認](13-prepare-management-vm.md#13-2-配備ツールを確認する) |

Bicepが未導入なら、`az bicep install`で導入します。Azure CLIで導入したBicepを使う場合は、すでにインストール済みでも、配備を実行するシェルで実行ファイルを確認します。

```sh
export BICEP_CLI="${AZURE_CONFIG_DIR:-$HOME/.azure}/bin/bicep"
"$BICEP_CLI" --version
```

Windowsでは `az bicep install` の後、標準配置なら `$env:BICEP_CLI = Join-Path ($env:USERPROFILE) '.azure/bin/bicep.exe'` を設定し、`& $env:BICEP_CLI --version` で確認します。

別の場所へBicep CLIを導入した場合は、`BICEP_CLI`にその実行ファイルのパスを設定します。直接実行した結果が`az bicep version`と同じ版であることを確認してください。

## 1-2. リポジトリをクローンする

既存のcloneを使う場合は、`git clone`を省き、そのリポジトリルートへ移動します。新しくcloneする場合は、本リポジトリの「Code」でclone URLを取得します。フォークを利用する場合はそのURLを選びます。

下記の`<...>`を実値へ置き換えてから実行してください。保存先は任意の空ディレクトリです。

```sh
DEPLOY_REPOSITORY_URL='<利用するリポジトリのclone URL>'
DEPLOY_CLONE_DIRECTORY='<任意のクローン先ディレクトリ>'

git clone "$DEPLOY_REPOSITORY_URL" "$DEPLOY_CLONE_DIRECTORY"
cd "$DEPLOY_CLONE_DIRECTORY"
```

以後のコマンドは、**リポジトリルート**（`azure.yaml`があるフォルダ）で実行します。利用するブランチ／リリースとローカル変更の有無を確認し、利用する版を構築・撤去が終わるまで保持します。

```sh
git status --short --branch
git rev-parse HEAD
```

Windows版Gitで作ったcloneをWSLでも使う場合は、両方のGitで`git config --get core.autocrlf`を確認します。Windows側が`true`でWSL側の設定が異なる場合、WSL側では`git -c core.autocrlf=true status --short --branch`で同じ改行条件の変更状況を確認できます。

新規cloneでは公開情報の混入検査フックを設定します。既存cloneでも`git config --local --get core.hooksPath`が`.githooks`を返すことを確認し、未設定ならインストーラーを実行します。既存の独自フックがある場合は[混入検査の手順](../public-data-guard.md#ローカルの検査)に従います。

```sh
python3 -I -B scripts/install_git_hooks.py
git config --local --get core.hooksPath
```

Windows版Gitで作った既存cloneでは、`git ls-files --eol -- .githooks`でフックの作業ツリー側が`w/lf`になっていることを確認します。`w/crlf`が残っている場合は、対象フックの内容を保ったまま、エディターで改行コードをLFにして保存します。

PowerShellの依存モジュールを、構築に使う端末でローカル検査します。

```sh
pwsh -NoProfile -File scripts/deployment/helpers/set-app-insights-cap.ps1 -CheckDependencies
```

必要なモジュールが未導入なら、次の方法で導入してから上の検査を再実行します。

```sh
pwsh -NoProfile -Command 'Install-Module -Name Az.Accounts,Az.ApplicationInsights -Scope CurrentUser -Repository PSGallery -Force'
```

企業がPowerShell Galleryを制限している場合は、承認済みの配布方法で同じモジュールを導入します。個人の端末キャッシュをコピーする前提にはしません。

## 1-3. Azure・Entra・DNSの担当と権限を確認する

Azure基盤、アプリ登録、利用者の認証に使う共通のMicrosoft Entraテナント（`tenantId`）を確認します。構築先サブスクリプションとEntraの現在のディレクトリをこのテナントと照合します。対象サブスクリプションや公開DNSの候補が複数ある場合は、導入担当者に確認します。

| 担当 | 必要な準備 |
| --- | --- |
| Azure構築担当 | 対象SubscriptionのOwner相当のAzure RBAC。RGとリソースの作成、カスタムRBACロールの定義と割当、リソースプロバイダー（RP）と必要な機能の登録ができること |
| Entra担当 | アプリ登録・フェデレーション資格情報の設定と、委任権限へのテナント全体の管理者同意を行える担当を確認する |
| SQL担当 | 共通テナントのSQL管理者グループのObject ID・表示名と、構築後のSQL保守を担当するメンバーを確認する |
| 管理接続担当 | 管理 VM へ接続する本人、Bastion の HTTPS で許可する公開 IPv4 CIDR、作業時のネットワーク許可と VM ログイン権限の付与担当を決める |
| DNS担当 | Azure Public DNSの公開ゾーンとACME検証専用ゾーン、両ゾーンのNS委任、チャレンジ用CNAME 2件、DNS用UAMIのロールを準備できること。構築実行者は、DNSゾーンとチャレンジ用CNAMEの読み取り、公開Aエイリアスの設定、証明書JobへのUAMI割り当てができること |

Azureポータルでは対象Subscriptionの「アクセス制御 (IAM)」→「アクセスの確認」→「マイ アクセスの表示」で構築実行者の割り当てを確認します。PIMを使う場合は、配備時に必要なロールを有効化できることも確認します。Entraのアプリ登録・管理者同意の権限は、認証用テナントで別に確認します。[Azure RBACのアクセス確認](https://learn.microsoft.com/ja-jp/azure/role-based-access-control/check-access)・[Entraの管理者同意](https://learn.microsoft.com/ja-jp/entra/identity/enterprise-apps/grant-admin-consent)

公開ゾーンとACME検証専用ゾーンは同じDNS用Subscriptionに置きます。DNS用UAMIの作成先Subscriptionは別にできます。DNS用SubscriptionとDNS用UAMIは、証明書Jobと同じAzure基盤側テナントを使います。公開名は1-4で決め、ゾーン・委任と権限スコープは[第02章](02-public-dns.md)・[第03章](03-dns-identity.md)で照合します。

### 監視の通知先とFirewall CAの更新に必要な準備

[第05章](05-build-infra.md)でAzure Monitorのアクショングループと監視規則を作成します。運用担当者と次を確認し、[第04章](04-params.md)で受信に合意したメールアドレスを設定します。

- リソース名や障害内容を受信してよい担当者と、[標準メールの受信試験](08-notification-test.md)を行う時間帯を決めます。通知先の指定はAzureの閲覧権限を付与しません。
- [アクショングループ](https://learn.microsoft.com/ja-jp/azure/azure-monitor/alerts/action-groups)を保存すると、メールアドレスの確認を求められることがあります。[第07章](07-notification-recipients.md)を先に読み、配備中も確認メールに対応できるようにします。設定が有効になると、構築中も実際のアラートが届く場合があります。
- Service Healthに対応するためアクショングループは `Global` です。地理的な境界を越えてデータが処理される可能性があるため、処理地域の要件と[Azure Monitorの利用料金](https://azure.microsoft.com/pricing/details/monitor/)を確認します。
- [第17章の監視ダッシュボード](17-deploy-dashboard.md)を配備する担当者と、[日次点検](../operations/azure-monitor.md#daily-health)を行う担当者を決めます。閲覧者本人が監視対象のメトリックとログを参照できるように権限を準備します。

FirewallのルートCAを自動更新する構成では、[署名・適用ジョブに追加する権限](../reference/architecture/firewall-ca-lifecycle.md#job-と権限)とAPI・Portalの確認経路を事前に確認します。適用ジョブには対象のApplication Gateway全体への書き込み権限が必要です。

## 1-4. 導入先の値を決める

次の変数はすべて導入先の値に置き換えます。製品名と環境名は資源名に使うため、組織内で既存資源と重複しない組み合わせを選びます。

```sh
export DEPLOY_SUBSCRIPTION_ID='<構築先Subscription ID>'
export DEPLOY_TENANT_ID='<構築・利用者認証に共通のTenant ID>'
export DEPLOY_PRODUCT='<資源名に使う製品名>'
export DEPLOY_ENVIRONMENT='<資源名とazd環境に使う環境名>'
export DEPLOY_LOCATION='<ネットワーク等の配置リージョン識別子>'
export DEPLOY_FOUNDRY_LOCATION='<選択モデルを提供するFoundryリージョン識別子>'
export DEPLOY_GATEWAY_FQDN='<Gatewayの公開FQDN。httpsやパスを含めない>'
export DEPLOY_PORTAL_FQDN='<Portalの公開FQDN。httpsやパスを含めない>'
```

| 決める値 | 確認すること |
| --- | --- |
| 製品名・環境名 | 英小文字で始め、英小文字・数字・内部ハイフンを使う。製品名は最大12文字、環境名は最大4文字 |
| 標準プロファイル | APIMのSKU、各サービスの初期容量、監査の保持期間などの標準設定を選ぶ。用途に合わせて `dev`（開発・試用）、`stg`（ステージング検証）、`prod`（本番）から選択する。環境名とプロファイルは別に決める。 [環境別の標準構成](../reference/configuration/environment-capacity.md) |
| リージョン | 基盤の `location`、Foundry 4用途の `foundryLocations`、Document Intelligence の `documentIntelligenceLocation` を決める。各用途の診断監査Storageは収集元と同じリージョンに配置する。 [監査ログの設計](../reference/audit/audit-log-design.md) |
| 公開FQDN・公開ゾーン | GatewayとPortalに異なる公開名を使い、Portalは `portal.` で始める。それぞれの公開名を管理するゾーンを確認する |
| IP計画 | 導入先で利用できる重複のないCIDRを、予備区画も含めて決める。Bastion を使う場合は VNet 内に専用の `/26` を確保する。 [公開例の割り当て](../reference/configuration/parameters.md#公開例のvnet割り当て) |
| 通知・証明書の連絡先 | APIM発行者、Azure Monitor通知、ACME連絡先を決める |

ここで決めた非秘密の値は、次節で用意する環境別の`evidence/`内の設定表へ控え、[04. 構築パラメーター](04-params.md)にも記入します。シェル変数はターミナルを閉じると消えるため、別の日や別ターミナルで続ける場合は自社の設定表から再設定します。secretの値をこの変数群へ追加しません。

## 1-5. 環境別のローカル領域を準備する

ここでAPIM識別子を持つparamsのひな型を作り、[第04章](04-params.md)でDNS・SQL管理者グループ・その他の構築入力を記入します。

公開資材はこの1つのcheckoutを正本として使い、実情報はリポジトリルートの`.local/`とazd専用の`.azure/`だけへ保存します。[共通ルール](../../AGENTS.md)に従い、この2領域はGit・公開文書・配布物へ含めません。ルートの`secrets/`・`.state/`、`params/`内の実params、アプリ直下の`.env.local`へ実情報を作らないでください。

標準構成 `prod`、`stg`、`dev` のいずれかを選びます。準備コマンドが、容量の標準値を記入済みの公開paramsから保護paramsを作成し、選んだconfigへの参照と秘密ファイルの保存先を設定します。容量は作成したparamsで確認します。 [環境の容量と保護設定](../reference/configuration/environment-capacity.md)

```sh
umask 077
export DEPLOY_PROFILE='dev' # 本番は prod、ステージング検証は stg
python3 scripts/setup/prepare_local_environment.py \
  --environment "$DEPLOY_ENVIRONMENT" --profile "$DEPLOY_PROFILE"
export DEPLOY_LOCAL_DIRECTORY="$(pwd)/.local/${DEPLOY_ENVIRONMENT}"
export DEPLOY_PARAMS_FILE="$DEPLOY_LOCAL_DIRECTORY/params.local.json"
export WORKFORCE_CONFIG="$DEPLOY_PARAMS_FILE"
```

Windows PowerShell 7では、リポジトリルートから次を実行します。保存先を自分のアカウントだけが読み取れるようにしたうえで、準備コマンドを実行してください。

```powershell
$env:DEPLOY_PROFILE = 'dev' # 本番は prod、ステージング検証は stg
python -B scripts/setup/prepare_local_environment.py --environment $env:DEPLOY_ENVIRONMENT --profile $env:DEPLOY_PROFILE
if ($LASTEXITCODE -ne 0) { throw 'ローカル環境の準備に失敗しました。' }
$env:DEPLOY_LOCAL_DIRECTORY = Join-Path (Get-Location).Path ".local/$env:DEPLOY_ENVIRONMENT"
$env:DEPLOY_PARAMS_FILE = Join-Path $env:DEPLOY_LOCAL_DIRECTORY 'params.local.json'
$env:WORKFORCE_CONFIG = $env:DEPLOY_PARAMS_FILE
```

初回の準備コマンドは、英小文字・数字の6文字からなる`services.apimInstanceId`をparamsへ保存します。同じコマンドで再開すると、生成済みの識別子を含む既存のparamsを保持します。

3つの公開ひな型では `network.firewallRootRotationEnabled` は `false` です。[第04章](04-params.md)で `monitoring.operatorEmailAddresses` の架空例を導入先の受信者に置き換えます。`constructionAccess.sourceIps` の例も承認済みの送信元に置き換えます。[自動検出を使う場合](04-params.md#construction-sources)は `constructionAccess` を削除します。準備コマンドは既存の入力を上書きしません。

| 保存先 | 用途 |
| --- | --- |
| `.local/<environment>/params.local.json` | 導入先のID・公開名・IP・グループ等の実設定 |
| `.local/<environment>/secrets/` | SSH鍵など、環境ごとの保護ファイル |
| `.local/<environment>/state/` | 容量検査、配備・ビルド・撤去の記録 |
| `.local/<environment>/generated/` | azdへ渡す一時生成入力。`main.parameters.json`は秘密を含み得るため保護する |
| `.local/<environment>/evidence/` | 設定表、試験結果、保存後の画面証跡 |
| `.azure/` | azdが管理する環境選択・配備先等。手動の証跡置場にはしない |

同じ環境を再開するときは、このparamsと記録を保持し、別profileの公開例で上書きしません。環境名・params・azd環境・Tenant／Subscription・stateの対応を照合し、同じcheckoutで構築・更新・撤去を同時実行しません。`.gitignore`は通常の追加を避ける補助であり、強制追加やフォルダー全体の共有を許可するものではありません。

## 次へ進む前の確認

- cloneしたルートに`azure.yaml`、`infra/config/`、`params/`がある。
- 環境別の`.local/<environment>/`を準備し、paramsにAPIM識別子が保存されたことを確認した。
- 上記ツールとPowerShellの依存検査が成功する。
- Azure／Entra／DNSの担当・権限、公開名とIP計画が決まっている。
- 選択したモデルの料金・地域提供・クォータと、組織の購入条件を確認する担当がいる。

次：[02. 公開DNSの準備](02-public-dns.md)
