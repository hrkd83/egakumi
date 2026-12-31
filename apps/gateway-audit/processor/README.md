# 本文監査の索引と検査ワーカーのモック

## Captureの索引

`index_archive.py run` はAzure Container Appsのスケジュールジョブとして動作します。Azure側のユーザー割り当てマネージドIDで、Private Endpoint経由のBlobストレージへ接続します。元のAvro Blobの着信を確認してから、監査ID、監査イベントの日時、元のBlob名を索引に保存します。

| 環境変数 | ジョブに渡す値 |
| --- | --- |
| `AUDIT_STORAGE_ACCOUNT_URL` | 監査StorageのBlob用HTTPSエンドポイント |
| `AUDIT_ARCHIVE_CONTAINER` | `gateway-audit-payload` |
| `AUDIT_INDEX_CONTAINER` | `gateway-audit-index` |
| `AUDIT_CHECKPOINT_CONTAINER` | `gateway-audit-state` |
| `AUDIT_CAPTURE_NAMESPACE` | Captureがパスに記録するEvent Hubs名前空間名 |
| `AUDIT_EVENT_HUB_NAME` | `payload-audit` |
| `AUDIT_AZURE_CLIENT_ID` | 索引ジョブのユーザー割り当てマネージドIDのクライアントID |
| `AUDIT_REPLAY_DAYS` | `prod` は90日、`stg` と `dev` は7日 |
| `AUDIT_MAX_FILES`、`AUDIT_RUN_SECONDS`、`AUDIT_INDEX_THREADS` | 1回の走査上限の目安。既定は6,000 Blob、240秒、8並列 |

Captureは `{Namespace}/{EventHub}/{Year}/{Month}/{Day}/{Hour}/{Minute}/{Second}/{PartitionId}.avro` で保存します。索引も同じパス構造を使い、拡張子は `.jsonl.gz` です。1つの索引Blobに、元のCapture Blobにある複数の監査IDをまとめます。作成専用なので同じCapture Blobを再処理できます。マネージドIDには、本文コンテナーの読み取りと、索引・チェックポイント各コンテナーの読み書き権限を与えます。チェックポイントは可変で、索引ジョブはこのBlobをリースして同時実行を防ぎます。 [Event Hubs Capture](https://learn.microsoft.com/azure/event-hubs/event-hubs-capture-overview#capture-windowing)

通常の走査は着信を待つため現時刻から5分引いたUTCの分を上限にして、前の実行位置から進みます。再走査はEvent Hubsの保持期間に7日を足し、`prod` は97日、`stg` と `dev` は14日を対象にします。保持期限近くに補完されたCapture Blobに、索引を作るための時間を確保します。実際の再走査が7日の余裕内で一巡することを、環境ごとの負荷試験で確認します。

索引Blobは作成から `prod` は2,557日、`stg` と `dev` は21日を超えるとライフサイクルの削除対象になります。日付の範囲を決めて索引を読み、`auditId` が一致する行の `blob` を確認してください。同じ要求が複数のBlobにまたがるときは該当する参照をすべて対象にします。本文のBlobがArchive層にある場合は、監査担当が原本を維持し、許可されたオンラインの調査先にコピーして復元します。 [本文監査の保管設計](../../../docs/reference/audit/gateway-payload-audit-design.md) · [Archive層の復元](https://learn.microsoft.com/azure/storage/blobs/archive-rehydrate-overview)

Responses WebSocket の推論を含む Blob は、推論ごとの監査 ID と接続開始時の監査 ID の両方で検索できます。接続開始時の ID から調べる場合は、接続中の時間帯も検索し、該当する Avro 内で `connectionId` が一致するイベントを `turnSequence` 順に確認します。本文の復元や連番の照合には各推論の `auditId` を使います。要求と応答は方向ごとに JSON イベントの配列として記録され、HTTP の Codex 要求を対象とする履歴変換には含めません。

ジョブのログには処理件数と走査の遅れを出力します。 `missingCaptureBlob` は一覧取得後に元のBlobを取得できなかった件数です。 `unreadableCaptureBlob` と `invalidAuditRecord` はそれぞれ、読み取れないCapture Blobと解釈できないイベントを示します。索引の走査で確認できる範囲は、Captureに着信して一覧に現れたBlobです。本文の欠落や着信遅延は、中継とEvent Hubsの監視を併用して調査します。

## サービス提供前の単発比較

Azure のリソースや実際の会話データは不要です。依存ライブラリを導入した環境で、次の合成試験を一度実行します。

```sh
cd apps/gateway-audit/processor
python3 -B test_history_acceptance.py
```

同じ合成要求を Capture の Avro から読み、履歴形式に変換し、復元したバイト列を元の要求と比較します。20 ターンの途中に編集・ツール結果・反復を含め、別の監査 ID での再試行も確認します。比較対象は現行の圧縮済み要求本文と、変換後の実体・参照一覧です。応答、索引、Azure の取引料金は含みません。全量の Avro を長期保存し続ける間は、この比較値だけ保存容量が減るわけではありません。

### Azure で保存条件を確認する場合

[保存対象と保持条件](../../../docs/reference/audit/gateway-payload-audit-design.md#responses-要求の保存と復元)のうち、実際の WORM やアクセス権の検証が必要なときに限り、次の開発用資材を使えます。通常構築から呼び出されず、常設の並行稼働は不要です。承認済みの試験範囲に他の要求が混じらない隔離環境を選びます。

1. 選択した環境のロックを取得し、保護した配備記録の `payloadAuditBootstrap.plan` と稼働中の ID、監査用 Storage、Container Apps 環境、Event Hubs を確認します。専用の鍵は暗号学的乱数 32 バイトとし、保護された保管先で復元できるようにします。コマンド引数やログに値を出しません。
2. 保持ポリシーの読取りに必要な場合に限り、ネットワークのリソースグループで [parallel-network.bicep](../../../infra/modules/audit/parallel-network.bicep) に `plan` を渡します。索引用サブネットから Azure Resource Manager への HTTPS を許可する専用規則です。既存規則の所有と優先度を確認します。
3. 監査のリソースグループで [parallel.bicep](../../../infra/modules/audit/parallel.bicep) の増分配備計画を確認します。`plan`、`storageAccountName`、索引の `indexDigest`、試験対象の開始時刻を表す UTC の分 `startUtc`、保護した入力から Base64 形式の `historyKey` を渡します。新しいコンテナー `gateway-audit-history` は開発用の Unlocked 22 日です。索引 ID に新コンテナーの Blob 読み書きと、新旧両コンテナーの保持設定の参照を付与します。旧コンテナーへの書き込みは追加しません。既存の同名リソース、保持設定または鍵との不一致を先に解消します。
4. 標準の手動ジョブは `startUtc` 以降の処理可能な範囲を走査します。終了時刻や監査 ID で限定できないため、対象外の通信が混じる環境では起動しません。合成要求の Capture 着信と 5 分間の待機後に一度起動します。
5. 原本と `historyVerified`、`historyPending`、`captureFallback`、`historyUnconfirmed` を照合します。処理が正常終了しても対象件数が合わなければ未確認です。未確定や遅着があれば原因を確認し、同じ開始時刻と鍵で再実行します。

個別の合成要求に限定する場合は、保存前に対象時間帯・要求のバイト数・送信時のダイジェストを照合し、一意に特定した要求だけを `RequestHistory.save` に渡します。鍵と保存範囲は `parallel_job.execute` と同じ設定を使います。復元した本文が送信時と一致し、同じ監査 ID で再処理しても実体と参照一覧の件数、ETag、作成日時、サイズが変わらないことを確認します。部分的な処理で Capture 全体の処理済み記録やチェックポイントを更新しません。

新ジョブは 1 要求 16 MiB、4,096 項目までを扱います。先行窓の探索は同じパーティションの当該 UTC 時間帯と直前 3 時間帯に限り、合計 128 ファイルまでです。欠落時は Event Hubs の保持期間中に再実行で照合し、全量の原本を維持します。各 Capture に対応する `.receipt` は、原本の作成日時と変換結果を記録します。`RequestHistory.restore` に監査 ID と終端を含む Capture の作成日時を渡すと、認証済みの参照一覧から監査コピーを復元できます。読戻しは原本を閲覧できる範囲だけで実施し、比較結果に本文や鍵を出しません。

単発試験後は手動ジョブの終了と、原本の受領・保存・索引が継続していることを確認します。既存の保存先、鍵、保持設定を維持し、追加権限と規則は今回作成した範囲を照合してから回収します。開発用の 22 日間は変更を防ぐ保持期間です。`gateway-audit-history` には期限後の自動削除規則がないため、試験データの回収時期と担当を運用記録に残します。

## 監査IDを指定した連番の照合

1. 監査担当は索引から対象のCapture Blobをすべて選び、必要な分だけ復元します。ダウンロードしたAvroと監査IDを書いた1行のテキストを、チェックアウト直下の `.local/<environment>/evidence/` に置きます。ディレクトリは所有者限定の700、ファイルは600にします。
2. macOS、Linux、またはWSLで、Python仮想環境に `python3 -m pip install -r apps/gateway-audit/processor/requirements.txt` を実行します。ネットワーク接続のない端末では依存ライブラリを事前に用意します。
3. チェックアウト直下から、同じ仮想環境のPythonでオフライン照合を実行します。次のファイル名と環境名は例です。監査IDは標準入力で渡すとコマンド履歴に残りません。

```sh
evidence_dir=".local/example/evidence"
python3 -I -B apps/gateway-audit/processor/index_archive.py reconcile - \
  "$evidence_dir/capture-1.avro" "$evidence_dir/capture-2.avro" \
  < "$evidence_dir/audit-id.txt"
```

コマンドは所有者限定の明示パスを最大128ファイル、1ファイル128 MiB、合計4 GiBまで受け付けます。リンクや同じパスの再指定は拒否します。出力は要求・応答別の終端、欠番、終端より後の断片、矛盾する終端の件数と状態です。ファイルやレコードの順序は任意で、同じ連番の再送は件数を増やしません。

照合コマンドの終了コード 0 は集計の成功を示します。通信と記録の状態は、要求・応答ごとに次の項目で確認します。

| 項目 | 読み方 |
| --- | --- |
| `turnStatus` | Responses WebSocket で `ended` は推論の終了イベントを観測済み（エラーを含む）、`interrupted` はその前に通信が終了、`unknown` は中継で判定できなかったことを示します。 |
| `captureStatus` | `captured` は受信した完結メッセージの監査コピーを中継のキューが受理、`empty` は本文なし、`partial` はメッセージなどが途中、`failed` は監査処理の失敗やキューでの破棄を示します。 |
| `chunksContiguous` | 選んだ Avro で終端の示す連番が揃い、範囲外の断片や不正なレコードもなければ `true` です。終端が未着、不正、矛盾の場合は `null` です。 |
| `sequenceComplete` | 従来の終端の `complete` と `chunksContiguous` が両方とも `true` の場合だけ `true` です。 |

たとえば `interrupted`、`captured`、`chunksContiguous=true` なら、推論の途中で通信が切れ、観測したメッセージの監査断片は連番どおりに揃っています。この場合も両方向の `sequenceComplete` は `false` です。`ended` でも、要求側で送信中のメッセージが途切れた場合はその方向だけ `partial` になり得ます。通信中断と `failed` が同時に発生する場合もあります。

旧形式や HTTP の記録、終端が未着、不正、矛盾の場合、`turnStatus` と `captureStatus` は `null` です。`invalidRecords`、`conflictingTerminal`、方向を特定できない `unattributedRecords` も確認してください。圧縮本文の展開や比較はしません。対象時刻の Capture が到着する前や必要な Blob を集める前は、欠番の判定を確定できません。定期索引ジョブはこの集約を実行しません。

## 検査ワーカーのモック

`inspection_mock.py` は合成データでアダプターとの受け渡しを確かめるローカル用の入口です。承認済み監査IDを `--approved-audit-id` で指定し、 `--events` または標準入力に合成のJSON Linesを渡します。同一方向の連番と終端を確認し、揃った本文断片を順番どおり模擬アダプターへ渡します。一時的な失敗時には同じ冪等キーを使います。出力は模擬の結果と失敗理由です。

第三者サービスへの送信は、接続先の選定と、APIMにおける認可結果の受け渡しが済んでから接続する構成です。

## ローカル試験

合成レコードで作ったAvroを使い、索引の項目、再実行、走査の再開と、模擬検査の対象制御、連番、再試行を確認します。Azureへの接続は不要です。

```sh
cd apps/gateway-audit/processor
python3 -m pip install -r requirements.txt
python3 -B -m unittest discover -s . -v
```
