# 監査・証明書状態Blobの容量

[3環境の初期配備値](../environment-capacity.md)

`monitoring.auditRetentionDays` は監査BlobのLocked WORM期間と、本文監査索引を作成後の日数で削除する条件に使う。`monitoring.auditPayloadTiers` は本文Blobの層移行条件を個別に定義する。 [サービス別JSON](../../../../infra/config/capacity/storage.json) · [本文監査の保管設計](../../audit/gateway-payload-audit-design.md)

| 対象 | `prod` | `stg` | `dev` |
| --- | --- | --- | --- |
| Locked WORM | 2,557日 | 21日 | 21日 |
| 索引の削除条件 | 作成後2,557日超 | 作成後21日超 | 作成後21日超 |
| Coldへの移行 | 作成後1日超 | 作成後1日超 | 作成後1日超 |
| Archiveへの移行 | 最終更新後1,095日超、かつ最終層変更後30日超 | 最終更新後16日超、かつ最終層変更後2日超 | 最終更新後16日超、かつ最終層変更後2日超 |

監査用StorageV2は基盤・Foundryの2アカウント、証明書状態用は別の1アカウント。Standardの既定容量5 PiBに対し、将来の本番の監査本文は最初の2,557日で約396 TB・ストレス時約45 MB/sの試算。WORMの保護期限が終わった後の削除は別途運用し、それまでに蓄積する量も追跡する。診断・Exportの追加データ量、WORM書込みと復元、監査照会との同時利用、500/503を測る。証明書状態は更新可能なBlobで、排他と同時実行の失敗を確認する。 [StorageV2の制限](https://learn.microsoft.com/en-us/azure/storage/common/scalability-targets-standard-account) · [WORMとライフサイクル](https://learn.microsoft.com/en-us/azure/storage/blobs/lifecycle-management-policy-structure#actions)
