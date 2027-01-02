# 運用手順

構築後の変更は[対象環境と記録の照合](common.md)から始めます。作業内容に応じて次の手順を選んでください。

| 作業 | 手順 |
| --- | --- |
| Gateway・Portalの個別配備、失敗した配備の再開 | [管理 VM からの配備](management-vm-access.md#管理-vm-から配備する) · [構築後の更新と配備の再開](deployment.md) |
| API・操作・ポリシーの変更 | [APIMのAPI定義とポリシー](apim.md) |
| AzureポータルからClaudeモデルを公開 | [Claude Messages APIの追加](claude-messages.md) |
| Portalの画面・ガイド・コードの修正 | [Portalの改修と切戻し](portal.md) |
| Foundryのモデル・容量・版の変更 | [Foundryモデルの個別配備](../tips/foundry-model-deployment.md) · [Foundryモデル管理](foundry.md) |
| 例外の購読キー発行・上限設定、CMプールの増設 | [購読キーと本人接続プール](access-and-keys.md) |
| 本人接続の定期処理、SQL台帳と障害復旧 | [Credential Brokerの運用](credential-broker.md) |
| 公開TLS・DNS用IDの更新 | [認証情報と公開TLSの更新](secrets-and-certificates.md) |
| Portal・Credential・Gateway OBO・Graph用アプリのフェデレーションを確認・切替 | [フェデレーション資格情報](portal-authentication.md) |
| 公開TLSの証明書Jobを確認 | [証明書Job](certificate-jobs.md) |
| WAF・外向き通信・監視・サービス容量の調整 | [基盤設定](platform-settings.md) · [NSG](network-security-groups.md) |
| Azure Monitorの監視とメール通知 | [通知先の確認](../setup/07-notification-recipients.md) · [標準メールの受信試験](../setup/08-notification-test.md) · [監視の受入試験](../testing/notification-alerts.md) · [通知条件と運用](azure-monitor.md) |
| リソースの稼働状況と容量の点検 | [Grafana での日次点検](azure-monitor.md#daily-health) · [監視ダッシュボードの個別配備](../setup/17-deploy-dashboard.md) |
| Windows 管理VMへの接続・権限の付与と回収・復旧 | [管理VMへの本人接続](management-vm-access.md) · [ポータルで Bastion に接続する](../tips/bastion-entra-rdp.md) |
| Foundryエージェントの本文と長期保管 | [本文監査の有効化](foundry-agent-audit.md) |
| 管理VMからの監査・ログ取得、ACA exec、SQL保守 | [管理VMの保守操作](management-client.md) · [SQLの権限と接続](management-sql-access.md) |
| 利用を終了し、所有資源を撤去 | [環境の撤去と再構築](teardown.md) |

初回構築は[構築手順](../../README.md#新規クローンから構築する)へ進みます。配備・更新の受入は[運用テスト](../testing/operations-tests.md)から作業に合うケースを選び、ローカル確認と実環境の結果を分けて記録します。利用できる運用コマンドは[スクリプト一覧](../../scripts/operations/README.md)を参照してください。
