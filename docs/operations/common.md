# 変更前後の共通確認

[運用手順](README.md) · [運用テスト](../testing/operations-tests.md)

## 対象環境と記録を確認する

初期構築では一つのローカルPCで作業し、第18章の[初回保管と一時許可の終了](../setup/18-verify-deployment.md#構築記録を保管する)を済ませます。運用移行後は[管理VMに本人で接続](management-vm-access.md#付与と接続)し、承認済みの版のチェックアウトで[維持管理資料の最新版](maintenance-records.md)を復元・照合します。環境の撤去は管理VM自体を削除するため、[撤去時の実行端末と作業用ファイル](teardown.md#撤去する)を先に確認してください。

新しいPowerShellセッションでは、本人のAzure CLIでテナントとサブスクリプションを確認してから、管理VMのリポジトリ直下で次を実行します。中断からの再開時は、前回の未保存の変更を先に確認します。復元先に異なる記録があれば元のファイルを保持し、新しいチェックアウトで最新世代を復元して照合します。

```powershell
$env:DEPLOY_ENVIRONMENT = '<ENVIRONMENT_NAME>'
$env:DEPLOY_PRODUCT = '<PRODUCT_NAME>'
$env:DEPLOY_LOCAL_DIRECTORY = Join-Path $PWD ".local/$env:DEPLOY_ENVIRONMENT"
$env:DEPLOY_PARAMS_FILE = Join-Path $env:DEPLOY_LOCAL_DIRECTORY 'params.local.json'
$env:WORKFORCE_CONFIG = $env:DEPLOY_PARAMS_FILE
python -I -B scripts/operations/maintenance_records.py restore --environment "$env:DEPLOY_ENVIRONMENT" --product "$env:DEPLOY_PRODUCT"
python -I -B scripts/operations/maintenance_records.py verify --environment "$env:DEPLOY_ENVIRONMENT"
```

POSIXで復元済みの入力を使う場合の環境変数は次のとおりです。

```sh
cd '<作業用のクローン先ディレクトリ>'
export DEPLOY_ENVIRONMENT='<ENVIRONMENT_NAME>'
export DEPLOY_LOCAL_DIRECTORY="$(pwd)/.local/${DEPLOY_ENVIRONMENT}"
export DEPLOY_PARAMS_FILE="$DEPLOY_LOCAL_DIRECTORY/params.local.json"
export WORKFORCE_CONFIG="$DEPLOY_PARAMS_FILE"
```

Azure CLI・azdの認証先、`.local/`内の環境名、paramsのTenant／Subscription・環境名、stateの所有記録と対象5RGを照合します。不一致のまま続行せず、別環境のstateや秘密を流用しません。同じ環境の構築・更新・撤去は実行順を調整してください。保護領域のリンクと所有者限定権限を確認し、秘密値はコマンド引数・通常ログへ入力しません。

`services.apimInstanceId`は構築時の値を保持します。APIM名は`apim-<environment>-<product>-<apimInstanceId>`で、更新・途中再開・撤去では同じ完全な資源IDを照合します。

| 記録 | 用途 |
| --- | --- |
| `.azure/` | azd専用の環境と配備先の設定 |
| `.local/<environment>/params.local.json`・`secrets/` | 対象環境の入力と参照configの指定、秘密入力 |
| `.local/<environment>/state/construction-access.json` | 初期構築を行ったPCでの一時許可と終了の記録。管理VMへの復元対象外 |
| `.local/<environment>/state/maintenance-generation.json` | 維持管理資料を取得・保管した世代の照合 |
| `.local/<environment>/state/latest.json` | 共通基盤の配備ID・outputs・所有資源・監査保護・ACA管理RGの記録 |
| `.local/<environment>/state/foundry-deployment.json` | 個別配備で読み戻したモデルの配備結果と、配備を見送った候補および理由 |
| `.local/<environment>/state/gateway-deployment.json`・`portal-deployment.json` | 各アプリの配備結果・イメージdigest・確認範囲 |
| `.local/<environment>/state/credential-broker-build.json`・`portal-build.json` | ビルドしたソースとイメージの対応、再利用・一時資源の回収結果 |
| `.local/<environment>/state/portal-api-auth-key.json` | PortalのAPI試用に使うKey Vaultの鍵の世代と版付き参照先。鍵の値は含まず、既存鍵を使う再配備時の照合に必要 |
| `.local/<environment>/evidence/<run-id>/` | 試行ごとの実測・証跡。配備完了と業務動作の合格を分けて記録 |

Gitからクローンし直しても`.azure/`・`.local/`は復元されません。維持管理資料に含まれない秘密入力と証跡は別途保護します。azdを使う作業では本人認証を行い、[対象のazd環境を設定・選択](../setup/05-build-infra.md#5-3-azd環境を作る)します。`.azure/` や認証キャッシュを転送しません。既存の記録を削除して再試行したり、名前からResource IDを推測してstateを作ったりしません。

## 計画してから個別に反映する

変更前にソースrevision・設定値・稼働digestを記録し、必要なDBのバックアップを確認してください。変更する操作に応じて[個別配備](deployment.md#同じ環境を更新する)または[対象別の運用手順](README.md)から計画を作ります。計画と現物を照合し、対象外の差分や進行中の操作がある場合は実行前に確認します。個別配備の計画は完全なARM差分表示ではありません。

## 完了と復旧を確認する

1. 今回の終了コードと更新された配備記録、実際の稼働digest・設定を確認する。過去の成功JSONやヘルス200だけを業務成功にしない。
2. 変更対象の正常・拒否と、既存のPortalログイン・代表APIを確認する。入力・出力や認証値を通常ログへ出さない。
3. 応答不明なら現物・配備・ジョブ履歴を読み、実行中・完了・失敗を区別する。変更要求を無条件で重ねない。
4. 切戻しは確認済み変更前のソース・設定・digestを使う。現在のDB・鍵との互換性を確認し、同じ個別コマンドを計画から実行する。変更対象外の値を一括で巻き戻さない。
5. 試験用の変更・追加配備・試験用権限を回収する。実測と残件は`.local/<environment>/evidence/<run-id>/`へ保護保存する。画面や大容量ログの一括採取は必要ない。
6. 構築入力や配備記録を更新した場合は、[管理VMでの世代管理](maintenance-records.md)に従い `save`、`verify` の順で変更を保管・照合する。競合時は新旧の資料を保全し、対象と変更履歴を確認する。作業を終えたら専用コンテナーへの一時権限を回収する。
