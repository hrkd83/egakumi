# 監査・証明書状態Blobの容量

[3環境の初期配備値](../environment-capacity.md)

`monitoring.auditRetentionDays` は監査Blobの保持ポリシーと、本文監査索引を作成後の日数で削除する条件に使う。`monitoring.auditPayloadTiers` は本文Blobの層移行条件を個別に定義する。 [サービス別JSON](../../../../infra/config/capacity/storage.json) · [本文監査の保管設計](../../audit/gateway-payload-audit-design.md)

| 対象 | `prod` | `stg` | `dev` |
| --- | --- | --- | --- |
| 監査Blobの保持ポリシー | `Locked` 2,557日 | `Unlocked` 21日 | `Unlocked` 21日 |
| 索引の削除条件 | 作成後2,557日超 | 作成後21日超 | 作成後21日超 |
| Coldへの移行 | 作成後1日超 | 作成後1日超 | 作成後1日超 |
| Archiveへの移行 | 最終更新後1,095日超、かつ最終層変更後30日超 | 最終更新後16日超、かつ最終層変更後2日超 | 最終更新後16日超、かつ最終層変更後2日超 |

`stg` と `dev` の `Unlocked` ポリシーは、管理権限があれば保持期間の変更やポリシーの解除ができる。通常運用では21日を経過した本文を確認してから削除する。環境を撤去する場合は撤去処理が一致する `Unlocked` ポリシーを解除する。 [Azureの保持ポリシー](https://learn.microsoft.com/azure/storage/blobs/immutable-storage-overview#locked-versus-unlocked-policies) · [環境の撤去](../../../operations/teardown.md#撤去する)

監査用StorageV2は基盤用1件、Foundry用4件、Document Intelligence用1件の計6アカウント、証明書状態用は別の1アカウント。Standardの既定容量5 PiBに対し、将来の本番の監査本文は最初の2,557日で約396 TB・ストレス時約45 MB/sの試算。本文は保持期間を過ぎてから運用で削除し、それまでに蓄積する量も追跡する。診断・Exportの追加データ量、監査Blobへの書込みと復元、監査照会との同時利用、500/503を測る。証明書状態は更新可能なBlobで、排他と同時実行の失敗を確認する。 [StorageV2の制限](https://learn.microsoft.com/en-us/azure/storage/common/scalability-targets-standard-account) · [WORMとライフサイクル](https://learn.microsoft.com/en-us/azure/storage/blobs/lifecycle-management-policy-structure#actions)
