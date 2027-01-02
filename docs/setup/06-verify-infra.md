# 06. 基盤の構築結果を確認する

前：[05. 共用基盤の構築](05-build-infra.md) · [README](../../README.md#新規クローンから構築する) · 次：[07. 監視の通知先を確認する](07-notification-recipients.md)

[第05章で実行した `azd up`](05-build-infra.md#foundation-deployment) の終了コードと配備結果を確認します。エラーや中断があれば、[失敗した場合](#失敗した場合)の手順で状態を確認してから再開します。

<a id="verify-infra"></a>

## 基盤構築の完了を確認する

1. 基盤構築コマンドの終了コードが `0` であることと、今回の `postprovision` の成功を確認します。
2. 今回更新された `.local/<environment>/state/latest.json` を開き、5つのリソースグループ、APIM、App Gateway、Foundry 4つと Document Intelligence 専用リソースを対象環境と照合します。`outputs.foundryProjects` で `proj-<stem>-language`、`proj-<stem>-audio`、`proj-<stem>-creative`、`proj-<stem>-workflow` がそれぞれ用途に対応する Foundry の配下にあることを確認します。 [Foundryとプロジェクトの配置](../operations/foundry.md#foundryとプロジェクトの配置) · [リソース名と論理キー](../reference/configuration/capacity/foundry.md)
3. `state/latest.json` の `outputs.gatewayFoundation.graphOboIdentity`、`outputs.gatewayFoundation.credentialOidcIdentity`、`outputs.portal.authIdentity` にある `id`（Resource ID）、`clientId`、`principalId` を、共通テナントの対応するユーザー割り当てマネージドIDと照合します。
4. `state/public-dns.json` で、Gateway・Portal用Aエイリアスが対象のApp GatewayのPublic IPに接続されたことを確認します。`postprovision` は証明書Jobの発行結果とApp Gatewayの配備結果を確認し、各公開名と最も長く一致するAzure公開DNSゾーンにAエイリアスを登録します。既存レコードのTTL・メタデータは保持し、別の接続先や同名CNAMEと競合した場合は停止します。公開HTTPSの疎通は[アプリ配備後の受入確認](18-verify-deployment.md#gatewayとportalの実接続)で確認します。
5. 初回はPortal用のContainer AppにMicrosoftのQuickstartイメージが配備されたことを確認します。初期イメージの段階では、App GatewayのPortalバックエンドが異常と表示されることがあります。既にPortalを配備した環境では、更新前のイメージが維持されていることを確認します。
6. Azure Monitorで対象の監視規則が有効で、通知先にこの環境の `ag-<stem>-ops` が設定されていることを確認します。`rg-<stem>-monitor` で共有ブックと `dash-<stem>-health` を確認します。初回はダッシュボードの枠があれば[第17章](17-deploy-dashboard.md)まで進めます。再配備時は既存のタブとパネルが保持されていることも確認します。
7. SQLサーバーのEntra管理者が指定したDBAグループであることと、SQL Private Endpointと両DBの配備を確認します。[第05章の一時許可](05-build-infra.md#construction-access)を使う場合は、`status` とAzureの設定で対象サービスを確認します。各経路に許可した送信元が[指定したIP・CIDRの範囲](../operations/construction-access.md#source-ips)または自動検出した1件と一致することを照合します。構築コマンドの終了コードと確認結果を `.local/<environment>/evidence/06/` に記録します。
8. Azure ポータルで対象 VNet の **サブネット** を開き、作成された名前と CIDR を[第05章の入力検査](05-build-infra.md#5-1-実行フォルダと入力を確認する)の `subnets` 出力と照合します。

### Azure Monitorの監視規則を照合する

Azureポータルの **モニター** → **アラート** → **アラート ルール** で、この環境の監視対象、条件、有効状態、通知先を確認します。アクショングループの名前だけで判断せず、対象のサブスクリプションと `rg-<stem>-monitor` を照合します。

ログ検索アラートは、対象のLog Analyticsワークスペース、評価するクエリ、必要な読み取り権限、評価エラーの有無も確認します。初回の評価待ちと異常なしを区別します。 [監視内容と運用](../operations/azure-monitor.md)

### Public IP の診断設定を確認する

基盤の配備後、Azure Firewall、Application Gateway、APIM の管理用、Bastion、Firewall CA Job の NAT 送信用の各 Public IP を Azure ポータルで開きます。資材が作成した診断設定で、送受信量やパケット数などのメトリックを含む `AllMetrics` が有効になり、構築対象の Log Analytics ワークスペース `log-<stem>` に送信する設定になっていることを確認します。 [Azure Public IP のメトリック](https://learn.microsoft.com/azure/azure-monitor/reference/supported-metrics/microsoft-network-publicipaddresses-metrics)

### Firewall CA の診断設定を確認する

Azure ポータルで下表のリソースを開き、**監視** → **診断設定**の `core-audit` で各カテゴリと送信先を照合します。送信先は、`rg-<stem>-monitor` の Log Analytics ワークスペース `log-<stem>` です。確認結果を `.local/<environment>/evidence/06/` に記録します。

| リソースグループ | リソース | 有効なログカテゴリ |
| --- | --- | --- |
| `rg-<stem>-nw` | `nsg-<stem>-inspection` | `NetworkSecurityGroupEvent`、`NetworkSecurityGroupRuleCounter` |
| `rg-<stem>-svc` | `kv-<stem>-rca` | `AuditEvent` |
| `rg-<stem>-svc` | `kv-<stem>-ica` | `AuditEvent` |

### ルート CA の自動更新を選択した場合の確認

1. `firewall-ca-renewal` の配備成功と、出力 `rootRotationActive` が `true` であることを確認します。日次・署名・適用ジョブのイメージがすべて確認済みの版で、`EGAKUMI_CA_ROOT_ROTATION` が `true` になっていることを照合します。
2. [定期ジョブの定義](../../infra/modules/firewall-ca/runtime.bicep)と照合し、3件ともトリガーが `Schedule` であることを確認します。日次ジョブは毎日 UTC 0時（日本時間9時）、署名・適用ジョブは5分ごとに起動します。

配備時刻と設定の照合結果を記録したら、次の確認に進みます。[初回の日次実行と両 CA の期限確認](../operations/secrets-and-certificates.md#firewall-ca-daily-check)は運用で行います。この章で次の実行時刻を待ったり、更新を強制したりする必要はありません。[世代交代の受入試験](../operations/secrets-and-certificates.md#ルート-ca-の自動更新を有効にする前に)は別に実施します。

### 管理経路を確認する

`management.accessMode=bastion` の場合は、`state/latest.json` の `outputs.managementBastion` を使い、AzureポータルでBastionの配備成功と Basic SKU、専用サブネットとその NSG、Standard SKU の静的 Public IP の関連付けを照合します。Bastion の利用者向け HTTPS 443 の許可元が、第04章で設定した CIDR と一致することを確認します。Azure が必要とするサービス通信は Bastion の NSG で許可します。診断設定で `BastionAuditLogs` の送信先が監査用 Log Analytics ワークスペースであることも確認します。 [Bastion の NSG 要件](https://learn.microsoft.com/azure/bastion/bastion-nsg) · [Bastion の監査ログ](https://learn.microsoft.com/azure/bastion/diagnostic-logs)

`management.accessMode=private` の場合は、既設の承認済み踏み台から到達でき、`management.rdpSourceCidrs` が実際の送信元と一致することを確認します。

Bastion の専用NSGでは、`VirtualNetwork` 宛の TCP 22／3389 が許可されていることを確認します。管理VMのNSGでは、選択した踏み台の送信元から実プライベートIP `/32` へのTCP 3389が終端拒否より前に評価されることを確認します。承認済み経路からのRDPと、経路外からの拒否をそれぞれ確認します。 [Windows管理VMへの接続](../operations/management-vm-access.md)

管理VMのパッチ診断は、VMが公開する対応カテゴリだけを基盤のLog Analyticsに送ります。パッチの評価・適用履歴はAzure Update Managerで確認できます。 [パッチ履歴の確認](https://learn.microsoft.com/azure/update-manager/query-logs)

### 本文監査と配備用ロールの回収を確認する

1. `state/latest.json` の `outputs.payloadAuditBootstrap` に中継と索引Jobの配備結果があることと、App Gatewayが監査中継の実プローブを `Healthy` と確認してから公開DNSを登録したことを確認します。
2. Event HubsでCaptureが有効になり、プラットフォーム監査Storageの `gateway-audit-payload` コンテナーが保存先、`id-<stem>-audit-capture` が実行用マネージドIDに設定されていることを確認します。このIDにコンテナー限定で割り当てた `Storage Blob Data Contributor` を稼働中の書き込みに使います。
3. `state/payload-audit-capture.json` と今回の構築ログで、Capture の配備結果を確認します。一時付与した場合は `state/capture-deployment-role.json` で、該当する割り当てが Azure 上から削除されたことを確認します。

## 失敗した場合

エラーが出た段階・配備名・エラーコード・correlation IDを控え、秘密値を含めず原因を確認します。失敗した配備やAzure側の利用制限は、同じコマンドを繰り返す前に対象工程の配備状態を確認します。

失敗した工程の終了コードと配備記録を保護領域に保存します。対象の Azure 操作が完了したことを確認し、資材または入力を修正してから再開します。

- 修正した資材の再適用で必要な構成に揃う場合は、同じ環境の入力と配備記録で[第05章の `azd up`](05-build-infra.md#foundation-deployment) を再試行します。
- 新規構築の検証で、途中まで作った設定が再適用後も残り、移行処理や旧設定の判別が必要になる場合は、今回作成した資源の所有と依存関係を確認してから、撤去と新規構築を行います。入力と証跡を保護保存し、監査保持や削除保護が有効な資源はその保護条件に従います。 [撤去と再構築の手順](../operations/teardown.md#撤去する)

Capture の一時ロールが残った場合は、プラットフォーム監査Storageのアクセス制御とActivity Logで対象の割り当てを確認します。必要な権限を持つ担当者は、元の端末の状態ファイルがなくても、同じ環境の保護paramsを使って次の操作で回収できます。状態ファイルがない場合は、Azure上の作成時刻から1時間が経過したこの構築の割り当てだけを検出し、削除後に不在を確認します。作成から1時間以内は進行中の処理がないか確認します。

```sh
python3 -I -B scripts/deployment/lifecycle.py recover-capture-access --config "$DEPLOY_PARAMS_FILE"
```

APIMのドメイン配備でAzureの操作が進行中なら、その操作の完了を待ちます。公開TLSの発行や非公開ACRへの到達性で停止した場合は、証明書用Jobの記録を確認します。 [APIMの更新仕様](https://learn.microsoft.com/azure/api-management/configure-custom-domain) · [証明書用Jobの再開条件](../operations/certificate-jobs.md)

Firewall CA の初回 Job で停止した場合は、対象の Job の実行履歴を開き、失敗した実行のコンソールログを確認します。`Firewall CA execution failed.` に続く処理名、HTTP ステータス、Azure エラーコードを証跡に控えます。Azure が詳細コードを返した場合は、Blob のアクセス権や Private Endpoint のどちらを調べるかの判断に使えます。

### Firewall CA の定期更新の配備を再開する

コア、Application Gateway、公開 DNS の構築後に Firewall CA の定期 Job の配備だけが停止した場合は、配備履歴で原因を確認します。処理中は完了を待ちます。失敗またはキャンセルで終了した場合は、原因を解消して、同じ環境の保護された入力・配備記録と同じイメージで次を実行します。

```sh
python3 -B scripts/deployment/lifecycle.py finish-firewall-ca --config "$DEPLOY_PARAMS_FILE"
```

再開時はサービス用リソースグループの所有、初回 CA の記録、稼働中の Firewall Policy、Application Gateway の信頼先を確認します。失敗した定期配備の記録がある場合、対象リソース、イメージ、ルート更新の有効化、権限を追加する対象、検査経路などの入力が一致する場合に限り再配備します。新旧ルートの併用中や以前の設定を確認できない場合は、配備履歴を残したまま[世代交代の状態と必要な権限](../reference/architecture/firewall-ca-lifecycle.md#ルート-ca-の世代交代)を照合します。

## 確認結果を記録する

各結果は実施時刻とともに `.local/<environment>/evidence/06/` に保存します。再適用した場合は、直近の設定変更後の結果を使います。

| 項目 | 完了とする証跡 | 保留時の扱い |
| --- | --- | --- |
| 管理 VM | 承認済み経路での実接続と経路外からの拒否を個別に確認。Bastion 使用時は対象の監査ログも照合 | NSG の設定確認だけでは実接続に合格を付けない。本人の次回接続時に照合する |
| Firewall CA の自動更新を有効にした場合 | 定期配備の成功、`rootRotationActive` と3ジョブのイメージ・自動更新設定・実行予定の一致 | 設定が一致しない場合は配備内容を確認。初回の日次実行は[運用手順](../operations/secrets-and-certificates.md#firewall-ca-daily-check)に引き継ぐ |
| 監視と通知 | 監視規則、対象とアクショングループの対応を照合 | [第07章](07-notification-recipients.md)で宛先、[第08章](08-notification-test.md)で受信を確認。各規則の評価は[監視の受入試験](../testing/notification-alerts.md)で確認する |

## 維持管理資料の保管先を確認する

管理用リソースグループに[第05章の専用ストレージとコンテナー](05-build-infra.md#maintenance-access)があり、BlobのPrivate Endpoint接続が承認され、ストレージのパブリックネットワークアクセスが無効であることを確認します。Blobのバージョン管理とBlob・コンテナーの30日間の論理削除、`StorageRead` の `log-<stem>` への転送を確認します。第18章で初回の保存と管理VMからの復元を確認します。

## 配備記録を次の工程へ引き継ぐ

第18章まで、作業PCの同じチェックアウトで `params.local.json` と `state/` を更新します。管理VMの接続確認に配備記録の転送は不要です。第14章では `azd up` で用意した Foundry のアカウント、プロジェクト、Private Endpoint、アクセス権を確認してからモデルを個別配備します。 [第14章のFoundryモデル配備](14-deploy-foundry.md)

[第07章](07-notification-recipients.md)で通知先を照合し、[第08章](08-notification-test.md)で標準メールの受信を確認します。受信確認の保留中も[第09章のAPIアプリ登録](09-entra-api.md)へ進めます。基盤の配備記録には第05章で作成した `state/latest.json` を使います。

既存環境で監視通知やFirewall CAを更新した場合は、再配備前に保存した認証用ID、フェデレーション資格情報、Web戻り先を再照合します。一致していれば、第09〜12章のアプリ登録・資格情報の設定をやり直す必要はありません。不一致がある場合は、設定を上書きせず、参照している環境とIDの変更有無を確認します。

次：[07. 監視の通知先を確認する](07-notification-recipients.md)
