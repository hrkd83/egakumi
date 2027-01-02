# 運用の受入試験

現行資材で構築した検証環境を使います。先に対象、保護params、前回の配備記録、復旧に使う値を照合し、計画モードがある操作は計画を実行します。変更後に実効設定と代表フローを確認し、試験用の変更を戻します。業務を中断する試験と復旧の試験は専用環境で実施します。

| 作業 | 確認すること |
| --- | --- |
| [Gateway・Portalの再配備](../operations/deployment.md#同じ環境を更新する) | 対象の設定・digest、既存セッションまたは購読の保持、代表APIの成功と未認証の拒否、中断後の再開 |
| [API・モデルの変更](../operations/apim.md) | ポリシーの適用先、公開操作、固定バックエンドとFirewall許可、必要なWAF、監査、元の設定への復旧 |
| [WAF・監視の保守](../operations/platform-settings.md) | 経路・関連付けの事前照合と途中失敗時の読戻し、Prevention、9用途の本文検査OFF、Speech STT・TTS共通のポリシーとAPIMの操作別検査、正常・拒否、ストリーム切断の有無、相関ログ |
| [Azure Monitorの監視と通知](notification-alerts.md) | 規則の評価、発報・復旧、アクショングループと宛先、実際の受信 |
| [監視ダッシュボードの更新](../setup/17-deploy-dashboard.md) | 監視対象の容量変更前後で計画を比較し、反映後にグラフと説明の上下限を実設定と照合。通知先やアプリの構成を維持し、運用者の閲覧権限で元の指標と比較 |
| [公開TLSとフェデレーション資格情報](../operations/secrets-and-certificates.md) | 公開TLSの版とAppGWへの反映、内部接続のSNI・証明書検証、CMの本人接続と資格情報の回収 |
| [フェデレーション資格情報の運用](../operations/portal-authentication.md) | 対象アプリと専用UAMIの照合、切替後のログイン・API試用とGraph OBO、旧資格情報を保持した期間の復旧 |
| [APIM購読キー](../operations/access-and-keys.md) | 必要時のみ `Released APIs` の試験用購読を手動作成し、製品の範囲、主副の切替、旧値と停止後の拒否を確認 |
| [Credential Broker](../operations/credential-broker.md) | 照合Jobが対象台帳とCMを照合し、未使用接続の回収・再試行を行う。SQL復元後にCM側と再照合し、正規の新規認証で再開する |
| [管理VMとSQL](../operations/management-vm-access.md) | 対象の担当者だけが付与中に接続・保守でき、付与前と回収後は拒否される。 [SQL側の担当者権限](../operations/management-sql-access.md) |
| [管理VMの保存ログとライブ保守](../operations/management-client.md) | `workspace-query` が許可したログを取得し、日常の閲覧担当者のDev APIトークン発行と対象外のログを拒否する。ライブ操作は承認したApp・Jobへ期限付きで付与し、回収後の新規トークン発行を拒否する |
| [NSGと経路](../operations/network-security-groups.md) | 採用する通信の実効規則、必要な業務・管理通信と未許可通信、変更の再開と正常化 |

## 判定と記録

計画、実行結果、読戻し、実際の業務呼び出し、復旧を分けて記録します。証跡は同じ環境の `.local/<environment>/evidence/` に保護保存します。 [テストの共通ルール](../../DEVELOPMENT.md#テストの共通ルール)
