# Gatewayの統合配備

共通基盤の上へ、APIMのAPI定義と認証窓口を一つの配備単位として配置します。APIMの標準診断へ要求のメタデータを記録します。

```text
apps/
├── api-gateway/
│   ├── apis/                   標準APIのJSON定義（1 API 1ファイル）
│   ├── policies/               APIMのXMLポリシー
│   ├── schemas/                API入出力のスキーマ
│   ├── api-publication.bicep   API・バックエンド・製品
│   ├── waf-*.json              GatewayとPortalの入口に適用するWAF契約
│   └── deploy/                 統合配備とAPIM・CM設定
└── credential-broker/
    ├── credential_broker/      内部FastAPIアプリ
    ├── sql/                    本人とCM接続の対応台帳
    └── deploy/                 DB・実行用ID・アプリの配備とイメージ構築
```

## 配備する

初回構築では、`azd up`による基盤構築、Entraのフェデレーション資格情報の照合、[Foundryモデルの個別配備](../../../docs/setup/14-deploy-foundry.md)を済ませた後、[Gatewayを個別配備](../../../docs/setup/15-deploy-gateway.md)します。個別更新・再試行では、構築済み基盤と同じparamsを使い、リポジトリのルートから実行します。

```bash
python3 scripts/deployment/deploy_gateway.py --config "$DEPLOY_PARAMS_FILE"
python3 scripts/deployment/deploy_gateway.py --config "$DEPLOY_PARAMS_FILE" --execute
```

1行目は Azure に書き込まず配備計画を作ります。保存済みの基盤記録や Foundry の配備一覧がない場合や `--deployment-name` を指定した場合は、計画時にも Azure を参照します。2行目は通常配備です。基盤・Foundry の現状を確認し、認証窓口のイメージ作成または再利用、credentials DB・CM・実行用ID、SQL初期化、Broker・照合ジョブ、APIM、対象パスのWAF調整の順に進みます。SQL初期化や起動に失敗した場合はAPI登録へ進みません。

既存のDB・CM接続は同じIDで更新します。paramsやconfigを書き換えず、秘密値をイメージへ入れません。[apis/](../apis/)にある標準API正本を常用で解決します。公開params/configの`apiDefinitions`・`publishApis`によるAPI選択・切替は廃止し、旧項目は空配列やfalseでも拒否します。定義は`<API名>.json`の1 API 1ファイルで管理し、モデルの配備設定とCMプロバイダーの設定を含めません。標準GraphのClient IDはparamsの`credentialProviders.graphDelegated`、表示名とpoolはconfigの同じ項目で管理します。追加のEntra providerは定義と登録を`additional[]`の論理名で照合します。CMの各物理providerはフェデレーション資格情報を登録してからGateway配備に進みます。Brokerの本人確認はCredentialアプリと専用UAMIを使います。

標準のOAuth接続には、購読不要の `core-entra-model-users` を使います。購読キーが必要な場合は、管理者がAzureポータルのAPIMで [`Released APIs` の購読を手動で作成](../../../docs/operations/access-and-keys.md)します。Gateway配備は利用者向け購読を作成しません。旧構成の検証用製品、関連付け、購読は増分配備で自動削除されません。更新時は既存の利用範囲も確認してください。

`Released APIs`（`released-apis`）には `released: true` のAPIと生成MCPを関連付けます。追加APIの既定は `false` です。`false` へ変更して配備すると、そのAPIと生成MCPをこの製品から外します。API本体とOAuth用の所属、購読は維持します。

本人接続の開始・完了確認・終了APIも `Released APIs` に関連付けます。ブラウザー用の匿名補助APIは製品に含めません。Gateway配備で製品を用意し、その成功を確認してからPortalを個別配備します。

計画は `.local/<environment>/state/gateway-plan.json` に保存します。実行時には APIM へ反映する前に、[現行資材とAzure上の定義を比較](current_publication.py)し、作成・更新・撤去の対象を同じディレクトリの `gateway-api-changes.json` に保存します。標準出力で各件数を確認できます。完了結果は `gateway-deployment.json` に残ります。実際のMicrosoftサインインと各業務APIの疎通は配備成功後に確認します。

Azure Speechを公開する場合は、API定義のPOST・本文形式・MIME契約から、SSMLの`/models/azure-speech/v1/synthesize`とWAVの`/models/azure-speech/v1/recognize`を選びます。両方とも既存の`wafpol-g-speech-<ID>`を使います。`<ID>`にはparamsの`services.apimInstanceId`を使います。

SpeechのWAFはPreventionを維持し、要求本文の検査を無効にします。SSMLとWAVを受け付けるため`920420`を調整し、`930110`は通常どおり有効にします。APIMの共通検査はContent-Typeの存在・単一値・MIME部分の非空を確認します。TTSでは`core-speech-ssml-guard`で実サイズを確認してDTD・ENTITY宣言を拒否します。公開WAVは`Content-Type: audio/wav`とし、codec指定はAPIMのバックエンド用ヘッダーに付与します。日本語の認識言語`ja-JP`は`azure-speech-v1.json`のバックエンドURLに明記します。[WAFの用途別構成と検証](../../../docs/testing/waf-compatibility.md)も参照してください。

PIIのApp Gateway WAFは、RESTの`g-pii-rest`、MCPの`g-pii-mcp`、Portalの`p-pii-redact`を各入口に適用します。Gateway側のデータ欄の除外はRESTの`text`とMCPの`params.arguments.text`に限定します。運用中のWAF設定は`scripts/operations/waf.py`で確認・更新します。 [PIIの設定と受入確認](../../../docs/testing/waf-compatibility.md#pii入口の除外をrestとmcpへ分ける)

[詳細な配備手順](../../../docs/setup/15-deploy-gateway.md)・[API定義](../README.md)・[認証窓口](../../credential-broker/README.md)・[運用と更新](../../../docs/operations/README.md)

## 継続配備

[gateway.yml](../../../.github/workflow-templates/gateway.yml.example)は、Azure OIDCで計画を確認する手動ワークフローの例です。反映は、SQL Private Endpointへ到達できる承認済み端末でDBA本人が配備コマンドを実行します。イメージは配備処理が管理VMで作成します。

音声の回帰試験用画面は`tests/browser/realtime.html`で管理します。`scripts/clients/realtime_browser.py`のローカル専用relayからだけ配信し、Portal・GatewayのイメージやAzure配備には含めません。

公開版は無効なワークフローテンプレートです。[有効化手順](../../../.github/workflow-templates/README.md)に従い、自身の環境を設定してから使用します。
