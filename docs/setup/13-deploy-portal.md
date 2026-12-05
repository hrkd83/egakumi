# 13. Portalを個別配備する

前：[12. Gatewayの個別配備](12-deploy-gateway.md) · [README](../../README.md) · 次：[14. 初回構築の受入確認](14-verify-deployment.md)

基盤に作成済みのContainer AppをPortal本体へ更新し、公開URLでヘルスを確認します。

## 基盤とPortal配備の分担

既存のPortal用DBとDBユーザー、マネージドIDを使います。Portal本体に切り替わり、公開 `/api/health` がHTTP 200を返すと、Application GatewayがPortalバックエンドのヘルスを確認できます。 [Portalの構成](../../apps/portal/README.md)

## 配備する

共用基盤、PortalのEntraアプリ登録、Gateway配備が完了した環境で、同じ環境の保護paramsと `.local/<environment>/state/latest.json` を使います。共用基盤の配備がSQLユーザー初期化まで完了していることを確認します。 [基盤のSQLユーザー初期化](05-build-infra.md#sqlユーザーを初期化する) · [PortalのEntraアプリ登録](08-entra-portal.md)

対象Azure環境へログインし、Python 3.11以上とBicep CLIを使える端末で、リポジトリのルートから計画を確認して実行します。

配備コマンドは公開HTTPSでPortalのヘルスを検査します。構築後に公開入口を絞った環境では、App Gatewayから見える実行端末や配備runnerの送信元IPv4アドレスが許可されていることを確認してから個別配備します。NATやプロキシを経由する場合は、その外向きIPv4アドレスを確認します。 [公開入口の制限](../operations/network-security-groups.md#構築後に公開入口を絞る)

```sh
python3 -B scripts/deployment/deploy_portal.py --config "$DEPLOY_PARAMS_FILE"
python3 -B scripts/deployment/deploy_portal.py --config "$DEPLOY_PARAMS_FILE" --execute
```

1. 管理VMで公開ソースをビルドし、非公開ACRへPortalイメージを登録します。管理VMにビルド時だけ必要な `AcrPush` を割り当て、終了後に回収します。
2. 基盤が作成したPortal専用DBに、第05章で用意したDBユーザーでSQL初期化ジョブを実行し、マイグレーションを適用します。再配備では適用済みのマイグレーションと既存の認証データを保持します。
3. 認証コールバックのWAF設定、Portalサブネットから公開GatewayへのHTTPS許可、Key VaultとマネージドIDの設定を配備し、Portal本体をdigest指定のイメージへ更新します。
4. Portalの正常なリビジョン、App GatewayのHTTPSバックエンドとプローブ、公開 `/api/health` を確認します。Container Appsの `/api/health/ready` はSQLを検査し、配備コマンドは公開 `/api/health/api-auth` でSQLと試用の暗号鍵を確認します。

Portal のモデル一覧と試用画面には、Gateway と同じ基盤の `foundryModels` から選んだ API・操作・モデルが表示されます。表示と試用の候補を、第12章の Gateway の結果と照合してください。

途中で失敗した場合は、原因を修正し、同じ環境の入力でPortal配備を再試行します。 [途中失敗時の再開](../operations/deployment.md#アプリ配備の途中で失敗した場合)

## 認証と保存データ

公開URLは、`portal.publicHostName` を使ったHTTPS URLです。独立した例示は `https://portal.example.com` です。App GatewayでTLSを終端し、WAFで検査してからFirewallを経由してACAへHTTPSで転送します。ブラウザー向けの戻り先、Secure Cookie、Origin検査は公開URLを基準にします。

PortalのサインインはOIDCを使います。Gateway向けのアクセストークンは本人の同意済み `Gateway.Invoke` を使って別に取得します。Portalは専用マネージドIDで取得したトークンを、Entraへ提示するクライアントアサーションとして使います。専用DBに利用者とログインセッションを保存し、試用資格情報は専用のKey Vault鍵で暗号化してサーバー内に保持します。文書・音声などの業務本文はPortal DBへ保存しません。[基盤の本文監査](../reference/audit/request-body-audit.md)を参照してください。

## GitHub Actions

継続配備には、同じ `deploy_portal.py` を呼ぶ設定例を参照します。 [GitHub Actionsの設定例](../../.github/workflow-templates/README.md)

## 受入確認

終了コード `0` を確認します。今回の `.local/<environment>/state/portal-deployment.json` で `status: deployed` と `publicHealthVerified: true` を確認し、[第14章](14-verify-deployment.md)へ進みます。
