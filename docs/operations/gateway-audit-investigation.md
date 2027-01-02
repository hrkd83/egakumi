# Gateway の監査記録から対象の要求を調べる

[管理 VM の保守操作](management-client.md) · [本文の保存と復元](../reference/audit/gateway-payload-audit-design.md) · [索引と連番の照合](../../apps/gateway-audit/processor/README.md)

最初に、承認された時間帯と要求 ID で対象を一つに絞ります。本文を開かずに分かる範囲を先に報告します。監査コピーには、PII 専用中継がマスキングする前の入力や Graph のプロフィールが含まれる場合があります。

## 調査範囲を決める

| 担当 | 保護された作業票で確認すること |
| --- | --- |
| 調査の承認者 | 案件、目的、UTC の開始・終了、対象サービス、要求 ID、閲覧できる人と項目を決めます。出力が必要なら、マスクする項目、受取人、受渡し経路、保管期限、削除担当と確認者も先に指定します。 |
| 権限の管理者 | 本人の現在の権限と継承を調べ、対象、開始・終了、付与・回収担当と割当 ID を記録します。VM ログイン、保存ログ、各コンテナーの権限を個別に扱います。 |
| 調査担当者 | [本人で接続](management-vm-access.md)し、管理 VM で標準の Blob ホスト名が承認された Private Endpoint の IP に解決されることと HTTPS の疎通を確認します。Azure CLI は本人で認証します。 |

最初は対象の保存ログに照会を限定します。Blob の確認には必要なコンテナーだけに、作業時間に限って `Storage Blob Data Reader` を付与します。索引は `gateway-audit-index`、原本は `gateway-audit-payload`、履歴形式を保存している場合は `gateway-audit-history` が対象です。原本の閲覧を認められていない人には履歴形式も公開しません。

コンテナーの読み取り権限は監査 ID 単位の制限を提供しません。索引や Avro に別の要求が混在するため、コンテナー全体の権限を渡せない場合は、権限のある調査担当者が管理 VM 内で照合し、承認された結果だけを返します。

## 要求 ID を照合する

1. 送信側の `apim-request-id` と UTC の送信から応答終了までの時刻を確認します。SSE では最初の応答から終端までを含めます。再試行は別の要求として記録します。
2. [APIM の識別情報](../reference/audit/audit-identification.md)に従い、対象の APIM と時間帯に限定して `ApiManagementGatewayLogs.CorrelationId` を照合します。`TraceRecords` の `gateway-request` にある `requestId` と `requestContext.requestId` がその要求に一致することを確かめ、`requestContext.payloadAuditId` を取得します。複数の段階の記録がある場合は、同じ監査 ID を指すことを確認します。
3. 入口は `AGWAccessLogs.TransactionId`、監査中継は対象アプリの `ContainerAppConsoleLogs` にある `audit_response_accepted` の入口トレース ID と監査 ID を突き合わせます。中継の受領記録だけでは Capture の保存完了を判定できません。
4. APIM 行を取得できないときは、保護済みの受入記録に送信側の要求 ID と Capture の応答終端の `apimRequestId` が対になっているか確認します。一意に一致した場合も、APIM の標準ログとの照合は未確認として残します。候補がない、複数ある、識別子が食い違う場合は、時刻や本文の類似で選ばずに止めます。

## APIM の標準ログが見つからないとき

[標準診断](../../apps/api-gateway/api-publication.bicep)では、要求・応答の本文の採取量を 0 バイトにし、要求のメタデータは保存します。[診断設定](../../scripts/deployment/helpers/diagnostics.py)は `GatewayLogs` と `GatewayLlmLogs` をリソース固有のテーブルへ送ります。本文監査の Capture は別経路です。

対象ワークスペースで[要求数とログ着信の比較](../../scripts/audit/apim-log-delivery.kql)を実行します。対象の APIM のリソース ID を指定し、照会画面の時間範囲も合わせます。既定では取り込みを少なくとも 30 分待った直近 24 時間を UTC の 1 時間ごとに調べます。長い SSE や取り込み遅延を考慮し、前後の時間帯と既知の完了要求を照合します。

| 観測結果 | 次の確認 |
| --- | --- |
| `RequestsWithoutLogs` | 要求数が正で標準ログが 0 行です。複数の時間帯で続くときは、下記の配送経路を調べます。 |
| `LogsObserved` | 標準ログが到着しています。対象要求の ID、トレース、[非収集項目](../testing/log-privacy.md)を個別に照合します。 |
| `NoMetricSamples` | メトリックの標本がありません。対象、照会権限、メトリックの転送設定と APIM 側の `Requests` を確認します。 |
| `NoRequestsObserved` | 要求数と標準ログがともに 0 です。既知の要求がある時間帯で再確認します。 |

表が存在しない、権限がない、照会に失敗した場合は未確認です。メトリックとログの件数は集計範囲が異なる場合があります。`LlmRows` は LLM ログを有効にした対象 API の呼び出しがあるときに確認します。

1. APIM 全体と対象 API の診断で `azuremonitor` ロガー、サンプリング率、本文採取量を照合します。Azure Monitor の診断設定では有効なカテゴリ、宛先のワークスペース、`Dedicated` を確認します。
2. 同じ期間を APIM リソースとワークスペースの両方から照会します。別形式の `AzureDiagnostics`、取り込み上限、[変換規則](../../infra/modules/monitoring/log-privacy.json)の受信・出力・エラーも確認します。系列がない場合は破棄件数を判定できません。
3. 仮想ネットワーク内の APIM は [Microsoft の通信要件](https://learn.microsoft.com/azure/api-management/virtual-network-reference)と NSG、経路、Firewall の許可・拒否を照合します。[標準診断の送信先](../reference/configuration/parameters.md#apim-の標準診断用の送信先)と本文監査の中継先を区別します。対象の Firewall と APIM サブネットに絞り、`AZFWApplicationRule` で `allow-apim-monitor-eventhub` と `allow-apim-monitor-ingestion` の許可、同じ宛先への拒否を確認します。共通宛先は `AZFWNetworkRule` の `allow-apim-monitor` が先に許可する場合があります。

復旧直後は古い要求がまとめて届くことがあります。[復旧後の要求の照合](../../scripts/audit/apim-log-recovery.kql)で対象の APIM と `restoredAt` に反映完了時刻（UTC）を指定します。`TimeGenerated` が反映後の範囲にある行のうち、要求 ID と `gateway-request` があるものを対象に、トレースの受付時刻で `NewRequest` と `EarlierRequest` を分けます。`TimeUnknown` と `Conflict` は個別確認が必要です。要求 ID やトレースがない行は集計に含まれません。遅延は受付から取り込みまでの時間で、API の処理時間を含みます。既知の新規要求を入口と中継にも照合し、過去の全件復旧や通知の発報は別に検証します。

標準ログの未着期間は、[利用量](../../scripts/audit/audit-usage.kql)や[認証主体](../../scripts/audit/audit-identification.kql)の集計が不完全になります。[失敗率の監視](../../infra/modules/monitoring/monitoring-bindings.bicep)も要求数の判定に必要な行を得られません。通知がない場合も失敗がなかったとは判断できません。

## 本文を出さずに確認する

1. 索引の UTC プレフィックスを、送信開始から終端、Capture の着信遅延を含む範囲に絞ります。日付をまたぐ場合は両日を調べます。`.jsonl.gz` を展開し、`auditId` が完全一致する行の `blob` を重複なく集めます。対象の名前空間、ハブ、索引と同じパスの `.avro` であることを確認します。最初の一致で探索を終了しません。
2. 原本の各 Avro で同じ監査 ID の行だけを選び、要求・応答を分けて[連番を照合](../../apps/gateway-audit/processor/README.md#監査idを指定した連番の照合)します。両方向の終端、欠番、終端を超えた断片、矛盾する終端、解析不能な行を確認します。未着、記録の欠落、途中切断は別々に記録します。連番だけで本文一致や SSE の正常終了を判定しません。
3. 通常の報告には、対象件数、方向別の欠番数、終端の有無、確認できなかった項目を使います。ID、パス、閲覧者、照合時刻などの明細は保護記録に限定します。

オフライン照合コマンド `index_archive.py reconcile` は、ファイルの所有者と権限を POSIX の方式で確認します。Windows の管理 VM では、承認済みの実行環境を使い、Windows 上の保護ファイルをそのまま別の領域に複製しないでください。対応する実行環境がなければ、承認された読取処理で [reconcile_sequences](../../apps/gateway-audit/processor/index_archive.py) にメモリー上の Capture レコードと監査 ID を渡します。

### Responses WebSocket の判定

1. `responses_ws_end` の接続 ID で `responses_ws_interrupted` を探します。後者があれば、その監査 ID の推論は終端イベントを観測する前に中断しました。Close が正常コードでも推論は途中の場合があります。待機中の切断は中断件数に含めません。
2. 推論の監査 ID ごとに `audit_loss` と `audit_response_accepted` を照合します。前者は監査側の異常、後者は Event Hubs による応答終端の受領を示します。送信バッチ全体の異常やプロセスの強制終了もあるため、同時間帯の中継ログも確認します。
3. 原本の両方向の終端で [通信と採取の状態](../../apps/gateway-audit/relay/README.md#responses-websocket)を読み、`chunksContiguous` と併せて次のように判断します。

| 観測結果 | 判断 |
| --- | --- |
| `interrupted` と `captured` または `empty`、連番は整合 | 通信は中断。その方向に届いた完結メッセージの断片に欠番なし |
| `partial` | その方向のメッセージ途中で通信終了。監査コピーは完全な JSON として扱わない |
| `failed` または監査の失敗通知 | 監査側で異常。中断も記録されていれば両方を報告 |
| `captured` でも欠番あり | 対象範囲と着信遅延を再確認し、未着が続けば保存経路を調査 |
| 旧形式、終端なし、矛盾、状態不明 | 判定を保留。旧形式の `websocket_disconnected` や `complete=false` だけで監査欠落を確定しない |

連番の整合だけでは、受信前のデータ、利用者側の受領、本文の一致は確認できません。

## 閲覧と復元を承認された場合

- **原本**　対象の方向と連番を確かめ、対象行だけを再構成します。圧縮本文や同じ Avro 内の他の要求をログ、画面、報告書へ一括出力しません。
- **履歴形式**　保存対象の Responses 要求に限ります。要求終端を含む Capture の作成時刻を UTC で確認します。[保存時の境界と保持条件](../../apps/gateway-audit/processor/parallel_job.py)を維持した読取処理で、[RequestHistory.restore](../../apps/gateway-audit/processor/request_history.py) に監査 ID とその時刻を渡します。参照一覧と各実体を検証し、復元した要求と原本の監査コピーをメモリー上でバイト単位に比較します。参照の欠落や検証失敗時は部分的な本文を出しません。復元用の鍵を操作端末や出力へ転記しません。応答と SSE は原本で確認します。
- **Archive**　原本の層と保持設定を維持します。復元担当者は、承認済みの非公開のオンライン調査先にコピーし、完了後に対象を再照合します。調査先は原本の層移行規則の範囲外とし、読み手と書き手を分けます。コピーは Blob 全体を含むため、混在する記録を扱えない調査先には復元しません。[保管・復元の確認](../setup/18-verify-deployment.md#本文監査の短期ライフサイクル)

### 保存済みの要求を照合する

承認された読取処理で [compare_request](../../apps/gateway-audit/processor/investigation.py) を使います。次の例の変数は処理内で作成します。本文、識別子、鍵をコマンド引数や出力に渡しません。

```python
from investigation import compare_request

result = compare_request(captures, history, audit_id=audit_id, apim_request_id=sent_request_id)
```

- `captures` には、対象の索引から選んだ各 Blob について、UTC 作成日時と Avro から読み取ったレコード列の組を渡します。要求終端を含む Blob の作成日を使います。応答の終了日やダウンロード日時を代用しません。
- `history` は保存時の対象・保持期間・鍵を使い、読取専用のストアで初期化した `RequestHistory` です。鍵を持つ承認済みの処理内で実行します。比較のために保存ジョブを再起動する必要はありません。
- 対象の応答終端と送信時の APIM 要求 ID が一致し、要求が復元できた場合だけ履歴を読みます。成功時は ID と要求本文の一致を示す真偽値だけを返します。終端の重複、参照の欠落、本文の不一致はエラーです。応答の連番、SSE の完了、送信時の本文との一致は別に確認します。

### 既存の監査ジョブで一致だけを確認する場合

本人による本文閲覧を伴わない照合に限り、案件ごとに承認された処理を使います。通常の保存ジョブをそのまま起動すると履歴やチェックポイントに書き込みます。読み取り専用の処理を今回の実行だけに指定できることを先に確かめます。

1. 対象の要求 ID と監査 ID、索引の候補、参照一覧と共有実体、実行期限を保護記録に固定します。混在する別要求は復元しません。必要な Blob を事前に特定できない場合は、権限の範囲を再検討します。
2. 既存ジョブのイメージ、実行 ID、鍵の参照、保存先、実行中の処理、継承を含む権限を照合します。履歴の一時的な読み取りが必要な場合は、別途承認を受け、対象コンテナーで Blob パスの完全一致、一覧取得の除外、UTC の期限を条件にします。既存の広い権限は条件付きの割当を追加しても狭まりません。
3. 原本と履歴の保持設定を確認します。ジョブから Azure 管理 API に到達できない場合は、承認された管理端末で対象リソースの ID と保持条件を実行前後に確認します。保存時と同じ保持条件を照合に使います。
4. 読み取りは索引で選んだ原本と承認済みの履歴に限ります。要求終端を含む原本の作成日時、両方向の連番、送信時の要求 ID、履歴から復元したバイト列を照合します。合成試験では送信記録の長さとダイジェストも確認します。処理が失敗したら停止した段階だけを報告し、例外本文や鍵を出力しません。
5. 終了を確認したら今回の割当だけを回収し、割当 ID とスコープから削除を確認します。実行結果の件数と一致判定、対象 Blob の読取記録、対象外アクセスや書き込みの有無を照合し、ジョブの通常設定と保持設定が維持されたことを記録します。

## 閲覧記録と回収

`LAQueryLogs` の照会記録と `StorageBlobLogs` の本人、対象、時刻、操作、成否を、承認・付与記録と照合します。Blob の取得記録だけでは、どの行を表示し、何を出力したかは分かりません。担当者は閲覧の有無、対象とした方向・項目、出力の有無、受渡しと廃棄の結果を作業票に追記します。本文や鍵は作業票に貼りません。

調査コピーを指定した期限までに削除し、確認者が不在を確認します。保持対象の原本・索引・共有実体は残します。今回の一時割当を回収して実効権限を読み戻し、[本人のサインアウトと新規接続の確認](management-vm-access.md#回収と実環境での確認)を別々に記録します。

## 合成データで確認する

リポジトリ直下から `python -B -m unittest discover -s apps/gateway-audit/processor -p test_investigation.py -v` を実行します。Avro を読み取った後と同じ構造の合成レコードを使い、別要求の混在、複数の索引、日付をまたぐ復元、断片や参照の欠落を確認します。Azure への接続、実際の Avro の読取り、本人の権限、Archive 復元は個別に確認します。
