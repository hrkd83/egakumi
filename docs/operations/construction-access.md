# 初期構築用の一時アクセス

[第05章の初期配備](../setup/05-build-infra.md#construction-access) · [第13章の接続確認](../setup/13-prepare-management-vm.md) · [第18章の運用移管](../setup/18-verify-deployment.md#finalize-construction)

初期構築の入力と配備記録は、同じ作業PCの同じチェックアウトで管理します。通常の `azd up` はSQL、Foundry、維持管理用ストレージを非公開で配備します。アプリとジョブの通信は構築中もPrivate Endpointを使います。

以下はPowerShellの例です。各コマンドの終了コードが0であることを確認します。POSIXでは `python` を `python3` に、`$env:DEPLOY_PARAMS_FILE` を `$DEPLOY_PARAMS_FILE` に読み替えます。実環境での通信と拒否ログの取得は受入確認が必要です。

<a id="source-ips"></a>

## 自動検出と送信元の指定を選ぶ

初期構築では、[第04章の入力例](../setup/04-params.md#construction-sources)に従って `params.local.json` の `constructionAccess.sourceIps` に、作業PCが使用する出口をまとめて指定できます。指定した場合は選択したサービスだけに同じ一覧を適用し、送信元を自動で追加しません。SQLとHTTPSで出口が異なる場合は、両方の出口を一覧に含めてください。

| 接続先 | 使用する操作 | `constructionAccess` を省略した場合 |
| --- | --- | --- |
| Azure SQL | SQLを対象にした `open` | SQLがTCP 1433の接続で観測した公開IPv4を1件使用 |
| Foundry・監査Blob・維持管理資料専用Blob | Foundry・監査Blobを対象にした `open` と、専用Blobへ保存する `finalize` | 専用Blobの診断ログから、操作ごとにHTTPSの送信元を1件取得 |

`sourceIps` は**公開IPv4の単体アドレスまたはCIDRを1〜100件、文字列の配列**で指定します。一覧には両方を混在できます。範囲全体が公開ユニキャストであることを確認してください。ひな型の文書用CIDRは対象外です。同じ一覧内での重複や範囲の重なりは認めません。例えば、あるCIDRとそこに含まれる単体アドレスは同時に指定できません。

| 指定方法 | Azure SQLの規則 | StorageとFoundryの規則 |
| --- | --- | --- |
| 単体アドレス、`/32` | 開始IPと終了IPが同じ1規則 | 単体IPを1件 |
| `/31` | 両端を含む1規則 | 両端をそれぞれ単体IPとして2件 |
| `/30` 以下のプレフィックス長 | 最初のIPから最後のIPまでを含む1規則 | 指定したCIDR全体 |

**Foundryを選択した場合だけ、Azure側の上限により `/31` を展開した後の規則数も100件以内に収めます。** 例えば `/31` が50件なら展開後は100件です。ここに単体IPを1件加えると合計101件になり、Foundryへの一時許可はできません。

`constructionAccess` を省略すると、SQLとHTTPSの送信元を別々に自動検出します。`sourceIps` を指定した場合、送信元の確認にLog Analyticsの検索権限は不要です。

**設定を保存しただけではアクセスは開きません。** `azd up` でも一時許可は作成されません。以下の `open --execute` と第18章の `finalize --execute` が、操作対象の経路だけに設定を使います。指定範囲内の全ての出口を利用する端末から通信できるため、作業に必要な範囲だけを選びます。本人認証と各サービスのアクセス権は引き続き必要です。

## 第05章で対象を選ぶ

`azd up` の成功後に、初期構築の担当者が作業PCから明示的に実行します。`open`、`close`、`finalize` は `--execute` を省くと計画だけを表示します。送信元IPをコマンド引数に渡す必要はありません。

```powershell
python -I -B scripts/operations/construction_access.py open --config "$env:DEPLOY_PARAMS_FILE"
python -I -B scripts/operations/construction_access.py open --config "$env:DEPLOY_PARAMS_FILE" --execute
python -I -B scripts/operations/construction_access.py status --config "$env:DEPLOY_PARAMS_FILE"
```

| 指定 | 目的と接続元の判定 |
| --- | --- |
| 省略または `--service sql` | SQLのDBA本人が両DBの移行を行う場合。`sourceIps` の指定またはSQLの自動検出を使います。 |
| `--service foundry-language`、`foundry-audio`、`foundry-creative`、`foundry-workflow` | 作業PCから該当アカウントで推論を直接試す場合だけ指定します。管理APIでのモデル配備には不要です。 |
| `--service audit-blob` | 作業PCで基盤側の監査Blobへの直接接続が必要な場合に使います。監査データの閲覧権限は別途必要です。 |
| 維持管理資料の専用Blob | 第18章の `finalize` だけが書き込みのために一時許可します。通常の `open` では選択できません。 |

複数のサービスが必要な場合は、例えば `--service sql --service foundry-language` のように対象をすべて列挙します。構築中に対象を変更する場合は、一旦 `close` で回収します。SQLが既に承認済みのPrivate Endpointで使える場合は、SQLの許可を省略できます。

Storageの空のIPv6規則は許可なしとして扱います。監査用と維持管理用のBlobでは、同一テナント・サブスクリプションのMicrosoft Defender for Storageのスキャナー（`Microsoft.Security/dataScanners`）に対する既存の規則を、ストレージアカウントごとに1件まで維持します。構築用の操作で規則を新たに追加しません。作業PCの一時許可を開くときと閉じるときに、変更前後でスキャナーの規則が同じか照合します。別のリソースへの規則や複数の規則があれば処理を停止します。維持管理用Blobは、一時許可を閉じると公開ネットワークアクセスが無効に戻り、信頼されたAzureサービス全体への例外も許可しません。

### SQLの送信元を確認する仕組み

標準の新規構築が対象です。SQLはEntra専用認証、指定のDBAグループ、TLS、Proxy接続を維持します。既存のサーバーファイアウォール規則や仮想ネットワーク規則がある場合は許可を追加しません。既設環境の転用時は、公開を有効にする前に、DB単位の許可がないことも非公開経路で確認してください。

1. `sourceIps` があれば指定値を使います。省略時は接続元の許可が空の状態でパブリックネットワークアクセスを有効にし、暗号化した本人接続でAzure SQLが返すエラー40615から送信元IPv4を取得します。
2. 各項目の開始IPと終了IPを設定した構築用規則を追加し、Azureで読み戻します。両DBで接続先・本人のDBA権限・DB単位の規則を確認します。
3. 第13章と接続の再開時は次のコマンドで両DBを確認します。第15・16章の移行処理も、構築記録、Azure側の許可と終了印を照合します。

```powershell
python -I -B scripts/operations/construction_access.py check-sql --config "$env:DEPLOY_PARAMS_FILE"
```

社内でTCP 1433が遮断されている場合や、自動検出でドライバーから接続元を特定できない場合は停止します。HTTPSプロキシを通るAzure管理APIとSQLでは送信元が異なることがあります。出口が切り替わる場合は、ネットワーク担当者とSQL・HTTPSの送信元を確認して `sourceIps` にまとめます。

### HTTPSの送信元を確認する仕組み

**`sourceIps` を指定した場合**は、選択した各HTTPSサービスにSQLと共通の一覧を使います。第18章でもこの一覧だけを専用Blobに一時許可します。送信元の自動検出と `StorageBlobLogs` の検索を省きます。専用Blobへの本人のアクセス権、作業PCからの公開経路、保存後の読み戻しと閉鎖後の拒否確認は必要です。

**`constructionAccess` を省略した場合**は、[専用Blobと診断ログの権限](../setup/05-build-infra.md#maintenance-access)を確認してください。作業PCの既定のプロキシ設定を使って専用Blobの `maintenance` コンテナーで `ListBlobs` を実行し、その要求が拒否された際の `StorageBlobLogs` を最長約10分間照会します。アカウント、今回生成した要求ID、操作、HTTP状態が一致する `CallerIpAddress` だけを採用します。IP確認サイトは利用しません。

- 第18章では実際の保管先で送信元を再取得し、許可後の一覧取得と保存後の読み戻しを確認します。
- 任意のFoundryと監査Blobの許可には、専用Blobで観測したHTTPSの出口を使います。接続先別にプロキシやNATが変わる環境では同じIPで到達できる保証がありません。許可を閉じて送信元を確認し、必要に応じて `sourceIps` を指定します。
- 診断ログに該当要求が現れない場合、IPv6のみの場合や複数候補がある場合は許可しません。ログの有効化、取り込み状況、検索権限、作業PCのDNSと経路を確認して再実行します。IP範囲を拡大しません。

## 長時間の中断・通信断と回収

```powershell
python -I -B scripts/operations/construction_access.py close --config "$env:DEPLOY_PARAMS_FILE" --execute
python -I -B scripts/operations/construction_access.py status --config "$env:DEPLOY_PARAMS_FILE"
```

- `azd up` と `azd provision` は、初期構築中の `open` の記録と Azure の設定を照合し、一時許可を自動回収してから再配備します。作業PCからの接続が引き続き必要なら、配備後に[第05章の 5-5](../setup/05-build-infra.md#construction-access)で再開します。`finalize` は初期構築を終了するときだけ実行します。
- 長時間の中断や送信元の変更の前には手動で閉じます。設定変更時は `close` と `status` で旧規則の回収を確認してから `params.local.json` を変更し、再度 `open` の計画から進めます。**Azure側に自動失効タイマーはありません。** 強制終了や通信断で回収できなかった場合は、復旧後ただちに同じPCから状態を確認し、`close` をやり直します。
- 変更前に `.local/<environment>/state/construction-access.json` に対象と途中状態を記録します。手作業で消したり、他の環境の記録をコピーしたりしません。構築中のIPを画面や公開ログに転記しません。
- SQLは構築規則を削除してから公開を無効にします。既に公開が無効で規則だけが残った場合、自動で公開を再開しません。管理担当者が規則の所有・影響と再閉鎖方法を確認し、回収を完了するまで移管を保留します。監査BlobはAzure Monitorの例外を維持します。
- 記録を確認できない場合は、Azureで対象ごとの公開状態、IP規則、既定拒否と本人権限を直接照合します。関係のない規則を削除しません。

## 第18章で構築を終了する

[第18章](../setup/18-verify-deployment.md#finalize-construction)の `finalize` で、保管対象、ストレージの保護と管理VMの通信規則を確認します。専用Blobへ保存して読み戻した後、作業PCの許可を回収し、公開経路の拒否を確認して専用ストレージの `construction-complete` に終了を記録します。閉鎖を確認できない場合や保存に失敗した場合は終了印を作りません。保存途中の失敗でも一時許可の回収を試みます。確認後に同じPCで再実行すると、同じ内容の世代を再利用できます。

終了後は `constructionAccess` を指定しても一時許可を再開できません。管理VMで[維持管理資料の復元と更新](maintenance-records.md)を行います。管理VMでの復元・照合と、作業PCから接続できないことの確認をもって引き継ぎを完了します。Private EndpointとNSGが制限するのはデータ通信です。Azure管理APIの操作元も制限する場合は、組織の権限管理と条件付きアクセスを別途適用します。

[Azure SQLのネットワーク設定](https://learn.microsoft.com/ja-jp/azure/azure-sql/database/connectivity-settings?view=azuresql) · [Blobの診断ログ](https://learn.microsoft.com/ja-jp/azure/storage/blobs/monitor-blob-storage) · [StorageBlobLogsの列](https://learn.microsoft.com/ja-jp/azure/azure-monitor/reference/tables/storagebloblogs)
