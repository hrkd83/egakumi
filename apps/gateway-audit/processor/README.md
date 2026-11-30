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

ジョブのログには処理件数と走査の遅れを出力します。 `missingCaptureBlob` は一覧取得後に元のBlobを取得できなかった件数です。 `unreadableCaptureBlob` と `invalidAuditRecord` はそれぞれ、読み取れないCapture Blobと解釈できないイベントを示します。索引の走査で確認できる範囲は、Captureに着信して一覧に現れたBlobです。本文の欠落や着信遅延は、中継とEvent Hubsの監視を併用して調査します。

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

`sequenceComplete` は渡されたレコードの連番と終端の照合結果です。圧縮本文の展開や比較はしません。対象時刻のCaptureが到着する前や必要なBlobを集める前は、欠番の判定を確定できません。定期索引ジョブはこの集約を実行しません。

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
