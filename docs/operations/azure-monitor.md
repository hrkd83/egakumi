# Azure Monitorで障害と通知を確認する

[第05章の基盤構築](../setup/05-build-infra.md#notification-foundation)でメトリック、ログ検索、アクティビティログの各アラート規則を作成します。いずれも運用担当者用の[アクショングループ](../../infra/modules/monitoring/monitoring.bicep) `ag-<stem>-ops` へ直接通知します。`<stem>` は `<environmentName>-<productName>` です。

**まずAzureポータルの「モニター」→「アラート」で対象環境と期間を選び、アラートの状態と履歴を確認します。** 受信時刻と発生時刻は異なる場合があります。メールはMicrosoftの標準書式です。環境と製品は規則名・説明で照合し、対象リソースや条件の詳細はポータルで確認します。運用担当者の対応状況と、監視条件が解消したかどうかは別に記録します。

## 検知と復旧の扱い

| 規則 | 評価 | 通知の読み方 |
| --- | --- | --- |
| メトリック `ma-` | 指標を1分または5分ごとに評価 | 同じ時系列の異常が続く間は再発報を抑え、Azure Monitorの解消判定後に復旧を通知 |
| ログ検索 `la-` | ログを定期的に集計。条件ごとに検索期間や猶予を設定 | 発報と解消を通知。時間窓から失敗が外れるだけで解消する場合があるため、復旧作業の結果を別途確認 |
| アクティビティログ `ala-` | 該当イベントの記録ごとに発報 | 自動解消の通知はなし。対象資源やService Healthの最新状態で確認 |

同じ障害で異なる規則やバックエンドが発報する場合があります。発報中に追加の失敗が起きても同じ規則のメールが増えるとは限りません。対象期間のログをまとめて確認します。データの取り込み、評価、メール配送に時間を要するため、評価間隔は到着時間の保証にはなりません。

## 監視対象と調査の入口

対象と閾値の正本は[監視規則](../../infra/modules/monitoring/monitoring-bindings.bicep)、[Firewall CAの監視](../../infra/modules/firewall-ca/monitoring.bicep)、[監視の共通設定](../../infra/config/capacity/azure-monitor.json)です。次の値は初期設定です。

| 対象 | 主な判定 | 最初に確認すること |
| --- | --- | --- |
| Application Gateway・Firewall | バックエンドの正常台数が1分平均で0、異常台数が5分平均で0超。Firewallの正常性が1分平均で0以下、または5分平均で100%未満 | バックエンド別の正常性、証明書、経路、Firewallの状態。初回構築では未配備のアプリも確認 |
| APIM | Premiumの容量が15分平均で80%超。15分の要求100件以上で5xxが5%超、少量時は3件以上かつ50%以上。要求のある区間で標準ログが30分の猶予後も未着 | SKU、要求数、上流の異常、[ログの到着と転送経路](gateway-audit-investigation.md) |
| 監査保存・使用量 | Blobの可用性が15分平均で99%未満、監査書き込み失敗、ログのエクスポート失敗、Application Insightsの課金対象の取り込みが24時間で設定値を超過 | 書き込み操作と応答、保存先ごとの権限、エクスポート設定、データ量の内訳 |
| 本文監査・索引 | 中継の欠損、受領の未確認、索引の進捗が30分間不明または遅れが30分超、データ異常や連続失敗 | [本文監査の調査](gateway-audit-investigation.md)で入口・中継・保存・索引を順に照合 |
| Event Hubs Capture | 30分間の滞留、15分間の保存停止、アーカイブエラー | 滞留、保存件数、保存バイト数とアーカイブログの各時系列 |
| 公開TLS・Firewall CA | 実行失敗、定期結果の未着、期限の接近 | [証明書の運用手順](secrets-and-certificates.md)でJob、Key Vault、実際の配信・適用結果を照合 |
| 管理操作 | 未解消の失敗、重要な権限や保護の変更、監査Storage・診断設定・ログエクスポートの削除成功 | 操作者、対象、変更計画、変更後の設定と監査の到達 |
| Azureの稼働状況 | サブスクリプションのService Health、Application Gateway・APIM・FirewallのResource Healthの `Unavailable` または `Degraded` | Azure側の影響範囲と更新情報、利用者側の実際の疎通 |

### 監査保存とCapture

[監査Blobの書き込み失敗](../../infra/modules/monitoring/audit-write-failures.kql)では、同じBlobで初回の追記が404になっても5秒以内に作成・追記が成功した場合や、作成競合の409後に5分以内に追記成功があった場合を除外します。追記の再開だけで欠損の有無は分かりません。ログ到着が遅れた場合も含め、[監査の保存結果](../testing/log-privacy.md)を照合します。

`CaptureBacklog`、`CapturedMessages`、`CapturedBytes` は[診断設定からログへエクスポートできないメトリック](https://learn.microsoft.com/ja-jp/azure/azure-monitor/reference/supported-metrics/microsoft-eventhub-namespaces-metrics)です。[メトリックアラート](../../infra/modules/monitoring/monitoring-bindings.bicep)で5分ごとに直接評価します。直近30分の滞留量の最小値が0を超える場合は滞留、直近15分の滞留量の最小値が0を超え、保存件数と保存バイト数の合計がそれぞれ0の場合は保存停止です。欠測では保存停止も正常も断定できません。保存が続く滞留、保存の停止、`AZMSArchiveLogs` のエラーはそれぞれ違う兆候です。

### 管理操作と保護設定

[対象操作](../../infra/modules/monitoring/management-scope.kql)の[失敗](../../infra/modules/monitoring/management-failures.kql)は再試行とログ取り込みのため15分待ち、その前の30分に起きた失敗のうち、同じ対象・操作・実行者で後続の成功が確認できないものを集計します。実行者が不明な場合は相関IDを使います。実行者も相関IDも不明な失敗は、別の成功で解消扱いにしません。

[重要な変更](../../infra/modules/monitoring/protection-changes.kql)は、`AzureActivity` に記録された権限、外部への公開、保持期間、監査経路などの属性で判定します。通常の再配備で発生するすべての書き込みを通知する仕組みではありません。必要な属性が記録されない変更もあるため、実際の設定と差分も照合します。監査Storage、診断設定、ログエクスポートの削除成功はログ転送が止まっても検知できるようアクティビティログで直接監視します。

### 証明書

公開TLSは残り14日未満、成功記録の未着は検査間隔の2倍に2時間を足した期間（最大48時間）で判定します。Job成功だけでは、Application Gatewayが新しい証明書を配信したことまでは確認できません。

Firewall CAでは次の3つを監視します。適用・切り戻しの結果はJobの履歴と `ContainerAppConsoleLogs` で確認します。

- `firewall-ca-execution` は直近15分の起動・実行エラー、切り戻しを検知します。
- `firewall-ca-expiry` は最新の期限が読み取れない場合と、中間CAが残り60日以内、ルートCAが残り850日以内の場合に発報します。日次Jobが記録する警告・重大の区分と、アラートの重要度は別に扱います。
- `firewall-ca-stale` は[日次確認と更新の停滞](../../infra/modules/firewall-ca/renewal-stale.kql)を調べます。日次結果が26時間届かない場合、更新要求後45分で発行が確認できない場合、発行後または処理中の記録から90分で適用が確認できない場合を検知します。初回は対象Jobの最初のログから26時間の猶予を設けます。ログがまだない場合は実行環境の作成時刻から26時間を計り、再配備のたびに猶予が延びないようにします。ログと作成時刻が両方取得できない場合は未着として扱います。

## メールが届かないとき

1. **発報がない場合**は、対象と期間、規則の有効状態、集計条件、直近の評価、診断ログの到着を確認します。ログ検索では規則の実行IDが対象ワークスペースを読めることも確認します。初回配備直後の未評価や欠測を正常と判断しません。
2. **発報がある場合**は、アラート履歴から通知先と[アラート処理ルール](https://learn.microsoft.com/ja-jp/azure/azure-monitor/alerts/alerts-processing-rules)による抑制を確認します。同じ条件で既に発報中なら、新しい通知が発生しない場合があります。
3. **送信先ごとに**[メールアドレスの確認](../setup/07-notification-recipients.md)、配信登録の解除、迷惑メール振り分け、組織の隔離とメール追跡を確認します。必要時に限り受信者と調整し、[受信試験](../setup/08-notification-test.md)を実施します。
4. **発報が集中した場合**は、[Azure Monitorのサービス制限](https://learn.microsoft.com/ja-jp/azure/azure-monitor/fundamentals/service-limits)を確認します。同じリージョン・同じメールアドレスへの通知には、サブスクリプションをまたいで1時間に100通の制限があります。制限中のメールが後で届く保証はありません。ポータルのアラート履歴で見落としを確認し、集中の原因と規則ごとの件数を調べます。

宛先や閾値は[監視設定の変更手順](platform-settings.md#監視通知先条件を更新しログを点検する)で変更します。受信待ちで基盤を再配備したり、障害を再現するために業務経路や監査保護を止めたりしないでください。

[監視の受入試験](../testing/notification-alerts.md) · [Azure Monitorのアラート](https://learn.microsoft.com/ja-jp/azure/azure-monitor/alerts/alerts-overview) · [アクショングループ](https://learn.microsoft.com/ja-jp/azure/azure-monitor/alerts/action-groups)
