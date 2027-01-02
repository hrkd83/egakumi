# scriptsの使い方

| フォルダー | 用途 | 主な入口 |
| --- | --- | --- |
| [setup/](setup/) | 環境別の保護入力とEntra登録情報を準備 | [prepare_local_environment.py](setup/prepare_local_environment.py)、[prepare_registration.py](setup/prepare_registration.py) |
| [deployment/](deployment/) | 基盤の構築・撤去、Gateway・Portal・監視ダッシュボードの配備 | [lifecycle.py](deployment/lifecycle.py)、[deploy_gateway.py](deployment/deploy_gateway.py)、[deploy_portal.py](deployment/deploy_portal.py)、[deploy_dashboard.py](deployment/deploy_dashboard.py) |
| [operations/](operations/) | 構築後の更新、証明書・モデル・監視・WAFの保守 | [運用コマンド一覧](operations/README.md) |
| [policy/](policy/) | APIMの共通ポリシーや手動追加API用のポリシーXMLをローカル生成 | [render_apim_policy.py](policy/render_apim_policy.py)、[render_apim_portal_policy.py](policy/render_apim_portal_policy.py) |
| [clients/](clients/) | Entra認証、REST・MCP、本人接続、音声の試験と組み込み例 | [動作テスト](../docs/testing/integration-tests.md)、[本人接続クライアント](../docs/reference/identity/connection-session-clients.md) |
| [validation/](validation/) | APIの疎通とWAFの検査、公開WAF manifestの生成 | [coverage_client.py](validation/coverage_client.py)、[waf_probe.py](validation/waf_probe.py)、[waf_contracts.py](validation/waf_contracts.py) |
| [audit/](audit/) | 監査ログの照合・利用量集計用KQL | [監査資料](../docs/reference/audit/request-body-audit.md) |
| [portal_local/](portal_local/) | Portalのローカル認証設定と開発用起動 | [ローカル認証テスト](../docs/testing/portal-local-auth.md) |
| [catalog/](catalog/) | 標準APIとモデル上限の読込・合成 | 配備とローカル検査で共用するPythonモジュール |

ルートの `install_git_hooks.py`、`check_public_data.py`、`check_secrets.py` はGitとCIの検査に使います。 [公開情報の混入検査](../docs/public-data-guard.md)

## 新規構築の順序

1. [事前準備](../docs/setup/01-prerequisites.md)で環境別の保護領域を作り、共通のテナントと構築対象を確認します。
2. [paramsの手順](../docs/setup/04-params.md)に従って入力を検査し、`azd up` で基盤を構築します。`azure.yaml` は `deployment/lifecycle.py` のhookを呼び、公開入口と本文監査を仕上げます。SQLユーザーとスキーマはGateway・Portalの配備工程で準備します。
   必要なときだけ[作業PCからの一時許可](../docs/setup/05-build-infra.md#construction-access)を行います。[基盤の配備結果](../docs/setup/06-verify-infra.md)を照合し、[Azure Monitorの通知先の確認](../docs/setup/07-notification-recipients.md)と[標準メールの受信試験](../docs/setup/08-notification-test.md)を行います。
3. [APIのEntraアプリ登録](../docs/setup/09-entra-api.md)から順に進め、[Graph用アプリとAPIMの本人接続を準備](../docs/setup/12-entra-graph.md)します。
4. [初期構築を進めてきたローカルPC](../docs/setup/13-prepare-management-vm.md)で、同じ環境の入力と記録、DBA本人の両DBへの接続を確認します。
5. [Foundryモデルの個別配備](../docs/setup/14-deploy-foundry.md)で `apps/foundry/deploy.py` の計画を確認し、`--apply` で反映します。
6. [Gateway](../docs/setup/15-deploy-gateway.md)、[Portal](../docs/setup/16-deploy-portal.md)の順に配備します。両コマンドの既定は計画で、実行時に `--execute` を指定します。
7. [監視ダッシュボード](../docs/setup/17-deploy-dashboard.md)は `deploy_dashboard.py` で Azure の構成と差分を読み取り、`--execute` で Grafana の画面定義を反映します。
8. [受入確認](../docs/setup/18-verify-deployment.md)の冒頭で維持管理資料の保管と一時許可の終了を行います。管理VMでの復元、公開ヘルス、代表APIの実接続と監視画面を確認します。発報・受信と重複の有無は[監視の受入試験](../docs/testing/notification-alerts.md)で別途確認します。

```sh
python3 -B scripts/deployment/lifecycle.py validate --config "$DEPLOY_PARAMS_FILE"
```

構築後は管理VMで[維持管理資料の最新版](../docs/operations/maintenance-records.md)を取得し、`python -B scripts/operations/release.py --config "$env:DEPLOY_PARAMS_FILE" --component all` で計画を確認します。`--execute` を付けてGateway、Portalの順に更新し、新しい世代を保存します。途中で停止した場合は同じparamsと基盤の配備記録で対象工程を再試行します。`azd down` は資料の保管先と管理VMも削除するため、実行前に[撤去手順](../docs/operations/teardown.md#撤去する)を確認します。

## 構築コードを読む

`deployment/lifecycle.py` が基盤の構築工程の順序を管理し、現在の資源の読戻しを `deployment/existing_resources.py`、ARM応答の共通検証を `deployment/arm_response.py` に置きます。 `deployment/helpers/` には入力合成、証明書、イメージ作成、ネットワーク、撤去などの処理があります。GatewayのAPI配備は [API Gateway資材](../apps/api-gateway/deploy/README.md)、Portalアプリと認証用DBの配備は [Portal資材](../apps/portal/deploy/) にあります。

環境別入力、秘密、state、生成物、試験証跡は `.local/<environment>/` の所定の位置に保存します。`.azure/` はazdが管理します。検証用CLIで生成する証跡も同じ保存境界を使います。 [保護領域の規約](../AGENTS.md)

直接実行のCLIはbytecode保存を抑止します。Pythonモジュールを開発時に直接読み込むときは `-B` を使います。テスト本体は [tests/](../tests/) にあります。
