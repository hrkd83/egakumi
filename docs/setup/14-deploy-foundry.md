# 14. Foundryモデルを個別配備する

前：[13. 管理VMでアプリ配備を準備](13-prepare-management-vm.md) · [README](../../README.md#新規クローンから構築する) · 次：[15. Gatewayを個別配備](15-deploy-gateway.md)

第05章で作成した Foundry アカウントにモデルを配備します。初回構築では、同じ環境の Foundry 配備記録を作成してから、第15章の Gateway と第16章の Portal の計画に進みます。対象環境とモデル候補が一致する検証済みの記録が既にあれば、14-3 で照合して使います。 [共用基盤の構築](05-build-infra.md) · [モデルの選定・増枠・見送りの条件](../tips/foundry-model-deployment.md#計画と配備)

## 14-1. 実行端末と入力を確認する

基盤構築に使った手元のチェックアウトで、対象環境の `.local/<environment>/params.local.json` と `state/latest.json` を確認します。管理 VM で実行する場合は、第13章で引き継いだ同じ環境の入力と基盤配備記録を使います。どちらで実行する場合も、`DEPLOY_ENVIRONMENT` と `DEPLOY_PARAMS_FILE` を選んだ環境に合わせ、Azure CLI のテナントとサブスクリプションを照合します。 [環境変数と入力の確認](05-build-infra.md#5-1-実行フォルダと入力を確認する) · [第13章の配備準備](13-prepare-management-vm.md)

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

反映の終了コード `0` と、`.local/<environment>/state/foundry-deployment.json` の `status: deployed` を確認します。同じ環境の基盤配備記録と照合し、今回公開するモデルが `foundryModels` にあることを確認します。`skippedFoundryModels` には見送りの理由が記録されます。Gateway と Portal は、確認できた配備を使って公開対象を選びます。

手元で Foundry を配備し、Gateway と Portal を管理 VM で配備する場合は、第13章の転送手順に従い、受信側の `-Artifact foundry` と送信側の `--artifact foundry` で、この環境の配備記録を引き継ぎます。管理 VM に同じ検証済みの記録があればそのまま使います。計画と反映の詳細は Foundry を実行した端末の保護領域で管理します。Gateway の計画に進む前に、実行端末の保護領域に配備記録が揃っていることを確認します。 [第13章の転送手順](13-prepare-management-vm.md#13-3-配備入力と記録を引き継ぐ)

Gatewayの公開前に、[配備ごとのコンテンツフィルター](../operations/foundry.md#コンテンツフィルターを確認する)の適用範囲と設定を確認します。

次：[15. Gatewayを個別配備](15-deploy-gateway.md)
