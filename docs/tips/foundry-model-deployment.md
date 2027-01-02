# TIPS: Foundryモデルを配備・更新する

初回構築では[第14章のFoundry配備](../setup/14-deploy-foundry.md)に従ってモデルを配備します。この TIPS は、第05章で作成した4つの Foundry アカウントでのモデル選定、追加、増枠、版変更、終了を扱います。個別配備では、基盤と同じ保護 params から対象を特定し、Azure で現在の配備を確認します。 [共用基盤の構築](../setup/05-build-infra.md) · [対象環境と記録の照合](../operations/common.md#対象環境と記録を確認する)

## 計画と配備

実行端末で Azure CLI の認証先と Foundry の対象サブスクリプション・リージョンを照合します。第05章で対象の4アカウントが正常に作成されていれば、前回の基盤やモデルの配備記録がなくても個別配備を計画できます。計画にはリソースグループ、アカウント、モデルとクォータの読み取り権限、反映には対象モデル配備の書き込み権限も必要です。 [基盤構築の完了確認](../setup/06-verify-infra.md#verify-infra)

次のうち、先に1行目を実行して対象、作成・増枠の予定、配備を見送る候補と理由を確認します。次に `--apply` を付けて反映します。計画時の Azure 操作は読み取りです。

```sh
python3 -I -B apps/foundry/deploy.py --environment "$DEPLOY_ENVIRONMENT"
python3 -I -B apps/foundry/deploy.py --environment "$DEPLOY_ENVIRONMENT" --apply
```

Windows の PowerShell の場合

```powershell
python -I -B apps/foundry/deploy.py --environment $env:DEPLOY_ENVIRONMENT
python -I -B apps/foundry/deploy.py --environment $env:DEPLOY_ENVIRONMENT --apply
```

計画の標準出力には作成・増枠・維持・スキップの件数が表示されます。配備ごとの変更前後の容量とスキップの理由は、`state/operations/` の今回の `*-foundry.json` で確認します。前提を照合できず停止した場合は、同じ記録の `issues` と Azure の現在の設定を確認します。作業用 worktree から主チェックアウトの稼働情報を使う場合は、両方のコマンドに `--runtime-root` で主チェックアウトを明示します。保護 params を個別指定する場合は `--params` を使います。

標準候補は `apps/foundry/models.json` で管理します。新規配備には、対象リージョンで提供される最新の GA 版、`GlobalStandard`、`NoAutoUpgrade` を使います。採用できる GA 版がない候補、最小容量に必要なクォータと配備可能量を確認できない候補、アカウントに配備枠の空きがない候補は見送ります。条件を確認できた新規候補に配備名順で最小容量を割り当ててから、残りを配備名順に利用可能な上限まで配分します。容量はモデルと SKU に対応する Azure の割当単位で扱い、TPM と RPM を区別します。 [モデル・版・容量の選定](../reference/configuration/capacity/foundry.md)

既存配備は、対象アカウント・モデル・版・SKU が照合でき、増枠の条件を確認できた場合に残量の範囲で増枠します。追加容量の余裕がない場合や増枠条件を確認できない場合は現在の容量を維持します。推論が引き続き提供される既存の廃止予定版も、現在の容量で維持します。プレビュー中や提供終了済みの既存配備は Azure に残し、個別配備の見送りとして記録します。Foundry アカウントの所有または既存配備の識別情報を照合できない場合は、配備を停止します。

計画時のクォータは読み取り時点の残量です。`--apply` は現在の配備と Azure の利用枠から計画を再計算し、変更直前にも残量を確認します。残量が減った場合は、その計画を上限に配備可能な容量まで引き下げます。最小容量に届かないか残量が確認できない場合は、新規候補を見送り、既存配備の容量を維持して次の対象に進みます。配備の識別情報が変わった場合や、Azure が書き込みを拒否した場合、結果を確定できない場合は、Azure の状態と保護された記録を照合してから計画を取り直します。

同じローカル環境の処理は `.operations.lock` で調整します。別環境やポータルから同じ利用枠を操作すると残量が変わるので、同じ枠を使う担当者と反映順を合わせます。

終了コード `0` と、今回の `.local/<environment>/state/foundry-deployment.json` が `status: deployed` であることを確認します。`foundryModels` の配備先・配備名・版・SKU・容量と、`skippedFoundryModels` の見送り候補と理由を確認します。Gateway と Portal の通常の反映時には、Azure 上の配備を改めて照合します。公開 API の利用可否は両アプリの配備後に合成入力で確認します。 [Gateway配備](../setup/15-deploy-gateway.md) · [Portal配備](../setup/16-deploy-portal.md) · [初回構築の受入](../setup/18-verify-deployment.md)

## 版の更新と配備の終了

版を変更するときは、現在の版・SKU・容量と利用先を照合し、対象 SKU で提供中の GA 版、提供終了日、API 互換性を確認します。対象を明示して一配備ずつ更新し、Azure の成功状態と版を読み戻します。容量変更や同じ配備名での互換性のある版変更は、Foundry の配備記録を更新し、代表 API と Portal の試用を確認します。公開モデル・API 契約・掲載内容を変えるときは、変更に応じて Gateway と Portal を更新します。 [版変更の手順](../operations/foundry.md#版変更新規配備を明示する) · [モデル変更後に反映する範囲](../operations/foundry.md#モデル変更後に反映する範囲)

利用を終えるモデルは、標準候補と Gateway、Portal、直接利用するアプリやエージェントの参照を見直します。候補から外した配備は Azure に残り、その間は配備数とクォータ使用量に含まれます。参照の切替と利用確認が済んだら、対象を Microsoft Foundry ポータルで明示的に削除します。環境ごと撤去する場合は、既存の `azd down` 手順で所有を照合して回収します。 [モデルを削除する手順](../operations/foundry.md#モデル配備を終了する) · [環境の撤去](../operations/teardown.md)
