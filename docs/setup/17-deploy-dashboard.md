# 17. 監視ダッシュボードを個別配備する

前：[16. Portalの個別配備](16-deploy-portal.md) · [README](../../README.md#新規クローンから構築する) · 次：[18. 初回構築の受入確認](18-verify-deployment.md)

Azure Monitor 組み込みの Grafana に、全体概要とリソース別のグラフを配備します。**Gateway と Portal の配備後に実行します。** この段階では各アプリの実行先とスケール設定がそろい、Portal の初期サンプルを監視対象にせずに済みます。

| 工程 | 配備する内容 |
| --- | --- |
| [第05章の基盤構築](05-build-infra.md#notification-foundation) | プロバイダー `Microsoft.Dashboard` と、監視グループ `rg-<stem>-monitor` の親リソース `dash-<stem>-health`。既存の画面定義は維持します。 |
| 第17章の個別配備 | 同じ親の子リソース `dashboardDefinitions/default`。タブ、構成図、パネル、参照先と表示基準をまとめて設定します。 |

`<stem>` は `<environmentName>-<productName>` です。アラート規則、メール通知、調査用の共有ブックは[第05章](05-build-infra.md#notification-foundation)で配備します。この章では変更しません。

## 17-1. 配備先と権限を確認する

1. [第14章のモデル](14-deploy-foundry.md)、[第15章のGateway](15-deploy-gateway.md)、[第16章のPortal](16-deploy-portal.md)が対象環境に配備されていることを確認します。初期構築では同じローカルPC、運用移行後は[管理VM](../operations/management-vm-access.md#管理-vm-から配備する)で作業します。
2. リポジトリのルートで、[第05章の入力と接続先](05-build-infra.md#5-1-実行フォルダと入力を確認する)を確認します。`DEPLOY_PARAMS_FILE` は同じ環境の `.local/<environment>/params.local.json` を指し、Azure CLI のテナントとサブスクリプションが一致していることを確認します。
3. [第01章の Azure 構築担当](01-prerequisites.md#1-3-azureentradnsの担当と権限を確認する)が同じサブスクリプションで Owner 相当の権限を持つ場合、通常は追加のロール付与は不要です。別の担当者に委任する場合は次の範囲で実効権限を照合します。

| 操作 | 必要な権限 |
| --- | --- |
| 計画・反映前後の確認 | 下表の各リソースの設定を読み取る権限。ダッシュボードは親の `Microsoft.Dashboard/dashboards/read` と子の `Microsoft.Dashboard/dashboards/dashboardDefinitions/read` が必要です。 |
| 第17章の反映 | 対象ダッシュボード配下の `Microsoft.Dashboard/dashboards/dashboardDefinitions/write`。親の `Microsoft.Dashboard/dashboards/write` は第05章で使います。 |
| 運用担当者の閲覧 | ダッシュボードの Reader、対象のメトリックとログを参照する権限。[日次点検に使うデータ](../operations/azure-monitor.md#daily-health)を本人が参照できることを確認します。 |

[配備先の照合処理](../../scripts/deployment/helpers/dashboard_resources.py)は全機能の構成で次の37リソースを読み取ります。これに加えて、子の `dashboardDefinitions/default` の有無と内容を確認します。

| グループ | 照合対象 |
| --- | --- |
| `nw` | Application Gateway、Azure Firewall、Firewall CA 用 NAT Gateway |
| `svc` | APIM、Key Vault 5件、Foundry 4件、Document Intelligence、Container Apps 4件、証明書と Firewall CA の実行環境、SQL Database 2件、Cosmos DB、ACR、証明書用 Storage |
| `monitor` | ダッシュボードの親、Log Analytics、監査用 Storage 6件、Event Hubs 名前空間、監査索引用の実行環境 |
| `maint` | 管理VM、維持管理資料用 Storage |

第17章の配備処理は Azure 管理 API を使います。SQL への接続、Blob 本文や Key Vault の秘密の読み取り、管理VMでのコマンド実行権限は不要です。このコマンドはロールを付与しません。[Azure Monitor の操作名](https://learn.microsoft.com/azure/role-based-access-control/permissions/monitor#microsoftdashboard) · [ダッシュボードの配備権限](https://learn.microsoft.com/azure/azure-monitor/visualize/visualize-use-grafana-dashboards#manage-a-dashboard-as-an-arm-template)

## 17-2. 計画を確認する

次のコマンドは Azure に接続し、対象環境の設定と既存の画面定義を読み取ります。Azure への書き込みは行いません。

```powershell
python -B scripts/deployment/deploy_dashboard.py --config "$env:DEPLOY_PARAMS_FILE"
```

POSIX では、この章の `python` を `python3`、`$env:DEPLOY_PARAMS_FILE` を `$DEPLOY_PARAMS_FILE` に読み替えます。

標準出力の JSON で `status` が `planned` であることを確認します。`tabs`、`panels`、`queries` はタブ、パネル、クエリの件数です。対象環境の構成と照合します。

| `action` | 次に行うこと |
| --- | --- |
| `create` | 画面定義の新規作成です。初回配備であることを確認して 17-3 に進みます。 |
| `update` | 既存の画面定義全体を更新します。ポータルで編集した内容を残したい場合は反映前に別名で保存し、17-3 に進みます。 |
| `unchanged` | 定義は一致しています。17-3 を省略して[表示確認](#verify-dashboard)に進みます。 |

対象は同じ環境の入力から特定し、**第17章の実行時に Azure の管理 API から現在の構成を読み取ります。** 画面用に SKU や台数を別途入力する必要はありません。計画の出力は変更の有無と件数に限られます。次の設定は[反映後の画面](#verify-dashboard)で Azure の実設定と照合します。

| 確認対象 | 照合する内容 |
| --- | --- |
| Application Gateway、Container Apps | 自動スケールの最小・最大台数、各アプリの最小・最大レプリカ数と1レプリカあたりの CPU・メモリ |
| APIM、Event Hubs、SQL Database | [環境ごとの容量](../reference/configuration/environment-capacity.md)を参考に、実際に配備した SKU と単位を照合。APIM はユニット数、Event Hubs は TU または PU、SQL は DTU または vCore と最大サイズを確認 |
| Azure Firewall、管理VM | Firewall の SKU と設定済みの容量範囲、管理VMのサイズと OS ディスク容量。取得できない値は個別に Azure の構成と照合 |
| PII マスク中継 | 全環境で専用中継と Cosmos DB を監視します。中継が見つからない場合は画面を更新せず、[第15章の配備](15-deploy-gateway.md#pii-relay)を確認します。`X-PII-Masking: false` の要求も同じ中継を通ります。 |
| 本文監査中継 | `relay` サブネットを省いた構成では本文監査中継・Event Hubs・監査索引用の実行環境を対象から外します。診断ログの保存先は引き続き対象です。 |

稼働状況のグラフは閲覧時に Azure Monitor から取得します。**台数の上下限などの表示基準には、直近の個別配備時の設定を使います。** SKU やスケール設定を変更したら、この章の計画を再実行し、差分があれば反映してください。

## 17-3. 画面定義を反映する

配備中は同じ画面をポータルで編集しないでください。書き込み直前に画面定義を再取得して変更があれば停止しますが、再取得から書き込みまでの間の編集を常に検知できるとは限りません。

```powershell
python -B scripts/deployment/deploy_dashboard.py --config "$env:DEPLOY_PARAMS_FILE" --execute
```

定義に差分があれば子リソースに書き込み、反映した内容を読み戻して照合します。終了コード `0` と出力の `status` が `verified` であることを確認します。17-2 のコマンドを同じ入力で再実行し、`action` が `unchanged` であることを確認します。

失敗や通信断のときは、同じ入力でまず計画を再実行します。対象や権限の不一致を解消してから、必要な変更だけを反映します。画面の修正のために Gateway や Portal を再配備する必要はありません。初期構築を中断する場合は[一時許可を回収](05-build-infra.md#construction-access)します。

<a id="verify-dashboard"></a>

## 17-4. 表示を確認する

Azure ポータルの **モニター** → **Grafana を使用したダッシュボード** で対象環境の `dash-<stem>-health` を開きます。

1. **全体概要** を先頭に、リソース別のタブを切り替えます。全機能を配備した構成では合計16タブです。構成図の色と凡例を確認し、表示幅を変えても各経路と接続先が対応しているか確認します。点線の動きは通信方向の例示です。通信量や疎通の根拠には使いません。
   - 幅を変えた直後に矢印だけが元の位置に残ったら、構成図の中にマウスポインターを移して接続先を再確認します。
   - 「選択したリソースのサマリ」の選択肢が全体概要を除くタブと同じ名前・順番であり、SQL Database を選ぶと両方のデータベースが表示されることを確認します。
   - 管理VMが構成図の「運用管理」、個別サマリ、全リソースのサマリに表示されることを確認します。同じ期間の管理VMタブで可用性の最終取得値と時刻を照合します。
2. Application Gateway の最小・最大台数と Container Apps の最小・最大レプリカ数を、配備先のスケール設定と照合します。構成上の上下限と期間中の稼働実績を区別します。SKU や容量を変えた環境では、その環境の値で表示されることを確認します。
3. [日次点検の手順](../operations/azure-monitor.md#daily-health)で各タブの参照先と時系列を確認します。初回稼働前、期間内に利用がない場合、閲覧権限が不足している場合を区別し、空欄を正常値として扱いません。

計画、反映、表示確認の結果と保留事項を `.local/<environment>/evidence/17/` に記録します。このコマンドは `state/` に配備記録を追加しません。

初期構築では、運用担当者による実通信の照合を待たずに[第18章の構築記録の保管と一時許可の終了](18-verify-deployment.md#finalize-construction)へ進みます。実通信を使った確認は[監視・保守の受入](18-verify-deployment.md#監視保守の受入)で行います。
