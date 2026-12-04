# 06. PortalとBrokerのSQLユーザーを準備する

前：[05. 共用基盤の構築](05-build-infra.md) · [README](../../README.md) · 次：[07. egakumi-apiを登録](07-entra-api.md)

基盤が作成した共通SQLサーバーのPortal用・Broker用DBに、それぞれスキーマ初期化用マネージドIDのSQLユーザーを作成し、対象DB内の `db_owner` を付与します。第04章で指定したSQL管理者グループの担当者が、管理VMからSQLのPrivate Endpointへ接続して実施します。

1. 同じ環境の保護paramsと `.local/<environment>/state/latest.json` を開き、対象のSQLサーバー、2つのDB、対応するスキーマ初期化用マネージドIDの名前とClient IDを確認します。
2. [初回構築でアプリごとのSQLユーザーを作る](../operations/management-sql-access.md#初回構築でアプリごとのsqlユーザーを作る)の手順を実行します。
3. Portal・Brokerで対象DBとIDの組み合わせを確認し、設定結果を環境別の保護証跡へ保存します。
