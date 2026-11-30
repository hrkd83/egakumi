# 07. PortalとBrokerのSQLユーザーを準備する

前：[06. ハブ＆スポーク接続（任意）](06-hub-spoke.md) · [README](../../README.md) · 次：[08. egakumi-apiを登録](08-entra-api.md)

基盤が作成した共通SQLサーバーのPortal用・Broker用DBで、それぞれの実行IDと初期化IDが接続できるようにします。第04章で指定したSQL管理者グループの担当者が、管理VMからSQLのPrivate Endpointへ接続して実施します。

1. 同じ環境の保護paramsと `.local/<environment>/state/latest.json` を開き、対象のSQLサーバー、2つのDB、各マネージドIDを確認します。
2. [初回構築でアプリごとのSQLユーザーを作る](../operations/management-sql-access.md#初回構築でアプリごとのsqlユーザーを作る)の手順を実行します。
3. Portal・Brokerで対象DBとIDの組み合わせを確認し、設定結果を環境別の保護証跡へ保存します。後続のアプリ配備が、それぞれの初期化ジョブでテーブルとスキーマを作成します。
