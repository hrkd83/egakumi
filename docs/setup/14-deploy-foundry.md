# 14. Foundryモデルを個別配備する

前：[13. 管理VMでアプリ配備を準備](13-prepare-management-vm.md) · [README](../../README.md#新規クローンから構築する) · 次：[15. Gatewayを個別配備](15-deploy-gateway.md)

第05章で作成した Foundry アカウントにモデルを配備します。初回構築では、対象モデルの配備結果を確認してから、第15章の Gateway と第16章の Portal の計画に進みます。既存環境では、今回の計画で作成や増枠の必要性を確認します。 [共用基盤の構築](05-build-infra.md) · [モデルの選定・増枠・見送りの条件](../tips/foundry-model-deployment.md#計画と配備)

## 14-1. 実行端末と入力を確認する

手元のチェックアウトまたは第13章で準備した管理 VM で、対象環境の `.local/<environment>/params.local.json` を確認します。`DEPLOY_ENVIRONMENT` と `DEPLOY_PARAMS_FILE` を選んだ環境に合わせ、Azure CLI のテナントとサブスクリプションを照合します。 [環境変数と入力の確認](05-build-infra.md#5-1-実行フォルダと入力を確認する) · [第13章の配備準備](13-prepare-management-vm.md)

計画と反映のたびに、入力から4つの Foundry アカウントを特定し、Azure 上の所有タグ、種類、リージョン、SKU、稼働状態と配備済みのモデルを確認します。前回の `state/latest.json` と `state/foundry-deployment.json` がなくても実行できます。既存の環境記録がある場合は APIM の世代や撤去状況も照合します。

計画にはモデルとクォータの読み取り権限、反映にはモデル配備の書き込み権限を使います。この工程は Azure の管理 API で行うため SQL 接続は不要です。同じ環境への反映を担当する端末は一つに決めます。 [対象環境と記録の照合](../operations/common.md#対象環境と記録を確認する)

## 14-2. 計画を確認して配備する

リポジトリのルートで先に1行目を実行します。終了コード `0` と `status: planned` を確認し、作成・増枠・維持の予定と見送りの理由を照合してから `--apply` を実行します。計画と反映の詳細は、実行端末の `.local/<environment>/state/operations/` に保存されます。

```sh
python3 -I -B apps/foundry/deploy.py --environment "$DEPLOY_ENVIRONMENT" --params "$DEPLOY_PARAMS_FILE"
python3 -I -B apps/foundry/deploy.py --environment "$DEPLOY_ENVIRONMENT" --params "$DEPLOY_PARAMS_FILE" --apply
```

Windows の PowerShell の場合

```powershell
python -I -B apps/foundry/deploy.py --environment "$env:DEPLOY_ENVIRONMENT" --params "$env:DEPLOY_PARAMS_FILE"
python -I -B apps/foundry/deploy.py --environment "$env:DEPLOY_ENVIRONMENT" --params "$env:DEPLOY_PARAMS_FILE" --apply
```

## 14-3. 配備記録を確認して引き継ぐ

反映の終了コード `0` と、`.local/<environment>/state/foundry-deployment.json` の `status: deployed` を確認します。今回の入力と `foundryModels` の配備先・配備名・版・SKU・容量を照合します。`skippedFoundryModels` には見送りの理由が記録されます。Gateway と Portal は、通常の反映時に Azure から現在の配備を取得して公開対象を選びます。

手元で Foundry を配備し、管理 VM で保存済みの基盤記録を使って Gateway と Portal の計画をオフラインで確認する場合は、同じ環境のモデル配備記録も引き継ぎます。第13章の転送手順で、受信側に `-Artifact foundry`、送信側に `--artifact foundry` を指定します。計画と反映の詳細は Foundry を実行した端末の保護領域で管理します。 [第13章の転送手順](13-prepare-management-vm.md#13-3-配備入力と記録を引き継ぐ)

通常の計画でモデル配備記録だけがなく、基盤記録にもモデル一覧がない場合は、Azure にモデル配備を照会します。保存済みの記録が壊れている場合や、対象環境と一致しない場合は処理を止めます。

Gatewayの公開前に、[配備ごとのコンテンツフィルター](../operations/foundry.md#コンテンツフィルターを確認する)の適用範囲と設定を確認します。

次：[15. Gatewayを個別配備](15-deploy-gateway.md)
