# 06. PortalとBrokerのSQLユーザーを準備する

前：[05. 共用基盤の構築](05-build-infra.md) · [README](../../README.md) · 次：[07. egakumi-apiを登録](07-entra-api.md)

基盤が作成した共有 SQL サーバーの Portal 用 DB と Broker 用 DB に、対応するスキーマ初期化用マネージド ID の SQL ユーザーを作成し、対象 DB 内の `db_owner` を付与します。第04章で指定した SQL 管理者グループの担当者本人が、管理 VM から SQL の Private Endpoint へ接続して実施します。

## 6-1. 作業時間中の管理VMアクセスを用意する

同じ環境の保護 params と `.local/<environment>/state/latest.json` で、管理 VM、共有 SQL サーバー、2 つの DB、対応するスキーマ初期化用マネージド ID の名前と Client ID を確認します。作業者本人は第04章で指定した SQL 管理者グループのメンバーであることを確認します。

標準構成では、作業端末の Azure CLI から第05章で配備した Bastion Standard を経由して接続します。[管理 VM への本人接続](../operations/management-vm-access.md)の手順で、作業時間中の SSH 許可、本人の VM ログイン権限、保守グループへの所属を用意します。組織で PIM を採用している場合は、対象 VM の `Virtual Machine User Login` を作業中だけ有効化します。企業の管理経路を選んだ環境では、同じ手順のプライベート接続経路を使います。 [企業の踏み台への切替](../tips/management-jump-host.md)

## 6-2. 管理VMでSQLユーザーを作成する

SSH 接続後に[管理 VM 上の本人認証](../operations/management-client.md#保護された入出力で保守コマンドを実行する)を行います。デバイスコード認証を使う場合は、組織が許可した方式で本人がサインインします。認証コード、トークン、パスワードを作業証跡に含めないでください。

[初回構築でアプリごとの SQL ユーザーを作る](../operations/management-sql-access.md#初回構築でアプリごとのsqlユーザーを作る)の SQL を対象 DB ごとに準備します。管理 VM 内で次を実行し、所有者だけが読み書きできる作業領域を作ります。

```sh
umask 077
SQL_WORK_DIRECTORY=$(mktemp -d "$HOME/sql-bootstrap.XXXXXXXX")
```

本人認証済みの SSH セッションで、VM 内の作業領域に `credentials.sql` と `portal.sql` を作ります。対象 DB ごとの SQL テキストを貼り付けて保存し、権限が `600` であることを確認します。SSH での VM ログインと、SQL に接続するための VM 内での Azure CLI の本人認証をそれぞれ確認します。

Broker の `credentials` と Portal の `portal` に対し、それぞれ対応する SQL と出力ファイルを指定して管理クライアントを実行します。両 DB で終了コードが `0` となり、出力が `ready` であることを確認します。

## 6-3. 結果を記録して作業用アクセスを回収する

管理 VM 内での実行コマンド、終了コード、DB ごとの結果を `.local/<environment>/evidence/06/` に記録します。途中で中断した場合は、DB ごとの実行結果を照合してから再実行します。

[管理 VM の回収手順](../operations/management-vm-access.md#回収と実環境での確認)に沿って、SQL と SSH のセッションを閉じ、VM 内の Azure CLI からサインアウトし、今回の VM ログイン権限、保守グループへの所属、SSH 許可を回収します。保守用 Bastion は次回の作業でも使用します。

対象 DB にスキーマ初期化用 ID の `db_owner` が付与され、作業用アクセスの回収結果が確認できたら、第07章へ進みます。
