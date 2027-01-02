# 16. Portalを個別配備する

前：[15. Gatewayの個別配備](15-deploy-gateway.md) · [README](../../README.md) · 次：[17. 監視ダッシュボードの個別配備](17-deploy-dashboard.md)

基盤に作成済みのContainer AppをPortal本体へ更新し、公開URLでヘルスを確認します。

## 基盤とPortal配備の分担

基盤が作成したPortal用DB、Private Endpointと用途別マネージドIDを使います。SQLユーザーとスキーマはこの工程で作成します。Portal本体に切り替わり、公開 `/api/health` がHTTP 200を返すと、Application GatewayがPortalバックエンドのヘルスを確認できます。 [Portalの構成](../../apps/portal/README.md)

## 配備する

共用基盤、Foundry モデルの個別配備、Portal の Entra アプリ登録、配備端末の準備、Gateway 配備が完了した環境で、同じ環境の保護 params を使います。 [基盤構築](05-build-infra.md) · [第14章のFoundryモデル配備](14-deploy-foundry.md) · [PortalのEntraアプリ登録](11-entra-portal.md) · [第13章の配備準備](13-prepare-management-vm.md) · [Gateway配備](15-deploy-gateway.md)

オフラインで計画を確認するときは、同じ環境の `.local/<environment>/state/latest.json` と `state/foundry-deployment.json` を使います。基盤配備記録がない場合は、計画時にも Azure から現在の基盤とモデル配備を読み取ります。モデル配備記録だけがなく、基盤記録にもモデル一覧がない場合は、モデル配備を Azure に照会します。通常の反映時は、今回の入力で対象を特定し、Azure の現在の状態を照合します。

対象Azure環境へログインし、Python 3.11以上とBicep CLIを使ってリポジトリのルートから計画を確認します。初期構築では第15章と同じローカルPC、運用移行後は管理VMで、構築時に指定したEntra DBAグループの担当者本人が反映します。同じ端末でAzure CLIの本人認証、対象リソースの配備権限、Portal用DBへの暗号化されたSQL接続、`pyodbc`とMicrosoft ODBC Driver 18 for SQL Serverを確認します。 [DBAの配備経路](15-deploy-gateway.md#3-基盤とdbaの配備経路を確認する)

配備コマンドは公開HTTPSでPortalのヘルスを検査します。構築後に公開入口を絞った環境では、App Gatewayから見える実行端末や配備runnerの送信元IPv4アドレスが許可されていることを確認してから個別配備します。NATやプロキシを経由する場合は、その外向きIPv4アドレスを確認します。 [公開入口の制限](../operations/network-security-groups.md#構築後に公開入口を絞る)

```sh
python3 -B scripts/deployment/deploy_portal.py --config "$DEPLOY_PARAMS_FILE"
python3 -B scripts/deployment/deploy_portal.py --config "$DEPLOY_PARAMS_FILE" --execute
```

WindowsのPowerShellから実行する場合は、第13章で準備したチェックアウトと保護paramsを確認し、DBA本人のAzure CLIセッションで同じコマンドを使います。

```powershell
python -B scripts/deployment/deploy_portal.py --config "$env:DEPLOY_PARAMS_FILE"
python -B scripts/deployment/deploy_portal.py --config "$env:DEPLOY_PARAMS_FILE" --execute
```


1. 専用サブネットの一時LinuxビルドVMで公開ソースをビルドし、Portalリポジトリに限った書き込み権限で非公開ACRに登録します。終了後にVMと一時権限を回収します。
2. DBA本人の接続でPortal専用DBに限って移行用IDへ一時 `db_owner` を付与します。SQL初期化Jobでマイグレーションを適用し、Portal実行用IDへ必要なオブジェクト権限を設定します。再配備では適用済みのマイグレーションと既存の認証データを保持します。成功・失敗とも移行用ユーザーを回収し、初期化と回収を確認した後にアプリ更新へ進みます。
3. 認証コールバックのWAF設定、Portalサブネットから公開GatewayへのHTTPS許可、Key VaultとマネージドIDの設定を配備し、Portal本体をdigest指定のイメージへ更新します。
4. Portalの正常なリビジョン、App GatewayのHTTPSバックエンドとプローブ、公開 `/api/health` を確認します。Container Appsの `/api/health/ready` はSQLを検査し、配備コマンドは公開 `/api/health/api-auth` でSQLと試用の暗号鍵を確認します。

Portal の Responses は言語用 Foundry で Responses に対応する実配備を取得します。ほかのモデルを使う操作では、Gateway と同じモデル能力表の候補と、対象アカウントの稼働中の配備を照合します。表示と試用の候補を、第15章の Gateway の結果と照合してください。配備の間に Responses の候補が変わった場合は [両アプリを同期](../operations/foundry.md#responsesの一覧を同期する)してください。

途中で失敗した場合は、原因を修正し、同じ環境の入力でPortal配備を再試行します。強制終了や接続断で回収を確認できない場合は、承認済み経路を使うDBAが次のコマンドで一時ユーザーと残存Job実行を回収してください。 [途中失敗時の再開](../operations/deployment.md#アプリ配備の途中で失敗した場合)

```sh
python3 -B scripts/deployment/lifecycle.py recover-sql-migration \
  --config "$DEPLOY_PARAMS_FILE" --component portal
```

## 認証と保存データ

公開URLは、`portal.publicHostName` を使ったHTTPS URLです。独立した例示は `https://portal.example.com` です。App GatewayでTLSを終端し、WAFで検査してからFirewallを経由してACAへHTTPSで転送します。ブラウザー向けの戻り先、Secure Cookie、Origin検査は公開URLを基準にします。

PortalのサインインはOIDCを使います。API試用が有効な環境では、初回サインインで同意済みの `Gateway.Invoke` も要求し、Gateway向けの試用資格情報を同じ本人のログインセッションに結び付けます。試用の接続情報がない既存セッションや、追加認証が求められた場合は試用画面から接続します。Portalは専用マネージドIDで取得したトークンを、Entraへ提示するクライアントアサーションとして使います。専用DBに利用者とログインセッションを保存し、試用資格情報は専用のKey Vault鍵で暗号化してサーバー内に保持します。文書・音声などの業務本文はPortal DBへ保存しません。 [基盤の本文監査](../reference/audit/request-body-audit.md)

各APIの「試す」で購読キーを選んだ場合と、ヘッダーの単発接続テストには、サインインした利用者がその場で入力したキーを使います。Portal への共通キーの配備や、Portal の実行 ID への購読キー参照権限の付与は不要です。 文書解析と音声通話で使用する [SQL 013](../../apps/portal/sql/013_subscription_operation.sql) を含む移行と実行権限の反映を確認します。 [Portalの操作手順](../../apps/portal/README.md#使い始める)

## GitHub Actions

GitHub Actionsの例では、同じ `deploy_portal.py` で読み取り計画を確認します。反映は承認済みの経路でDBA本人が実行します。 [GitHub Actionsの設定例](../../.github/workflow-templates/README.md)

## 受入確認

終了コード `0` を確認します。今回の `.local/<environment>/state/portal-deployment.json` で `status: deployed` と `publicHealthVerified: true` を確認します。

[第15章で Responses WebSocket を開通した場合](15-deploy-gateway.md#pii-relay)は、実経路の受入を終えてから [Responses の一覧を同期](15-deploy-gateway.md#responses-catalog)します。初回構築では、この章で Portal 本体が稼働してから Broker と Portal の一覧をそろえます。受入が保留中の場合は WebSocket の案内を保留します。

初期構築では、続けて[第17章で監視ダッシュボードを配備](17-deploy-dashboard.md)します。SQLなど構築用の一時許可が不要になったら[第05章の `close`](05-build-infra.md#construction-access)で回収します。中断する場合も必ず回収してください。初回の記録保管と構築終了の手続きは[第18章](18-verify-deployment.md#finalize-construction)で行います。
