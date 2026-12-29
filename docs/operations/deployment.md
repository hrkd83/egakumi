# 構築後の更新と配備の再開

## 同じ環境を更新する

[対象環境と記録](common.md)を確認し、変更対象に応じた入口を選びます。Windows 管理 VM を使う場合は、[管理 VM から配備する](management-vm-access.md#管理-vm-から配備する)に沿って資材の更新、本人認証、反映と回収を進めます。

| 変更対象 | 実行する入口 |
| --- | --- |
| 共通基盤の設定 | [WAF・外向き通信・監視・容量](platform-settings.md)から対象を選び、変更後に現物と構築入力を合わせます |
| Foundryのモデル | 標準候補の作成と増枠は[Foundryモデルの個別配備](../tips/foundry-model-deployment.md)。[手動の容量変更](foundry.md#容量だけを変更する)・[版の変更](foundry.md#版変更新規配備を明示する)は配備ごとに行う |
| Gatewayのみ | `python3 -B scripts/operations/release.py --component gateway --config "$DEPLOY_PARAMS_FILE"`で計画を確認し、`--execute`で反映 |
| Portalのみ | `python3 -B scripts/operations/release.py --component portal --config "$DEPLOY_PARAMS_FILE"`で計画を確認し、`--execute`で反映 |
| 両アプリを順に更新 | `python3 -B scripts/operations/release.py --component all --config "$DEPLOY_PARAMS_FILE"`で計画を確認し、`--execute`でGateway→Portalを実行 |

Gateway・Portalの反映は、対象SQL Private Endpointの名前解決と到達が確認済みの端末でDBA本人が行います。Azure CLIの本人セッションとODBC Driver 18、配備用Pythonの`pyodbc`を用意します。 [Gateway配備](../setup/15-deploy-gateway.md) · [Portal配備](../setup/16-deploy-portal.md)

初回構築は[第05章の基盤構築](../setup/05-build-infra.md)から進めます。[構築結果の確認](../setup/06-verify-infra.md)、[送信ドメインのDNS検証](../setup/07-notification-dns.md)、[日本語の監視通知の個別配備](../setup/08-notification-delivery.md)と第09〜13章を済ませ、[第14章のFoundry配備](../setup/14-deploy-foundry.md)でモデルを配備します。Gateway、Portalの順に配備し、[第17章](../setup/17-verify-deployment.md)でアプリと稼働中の通知設定を確認します。通知の発報と受信は[全アラート試験](../testing/notification-alerts.md)で確認します。

構築後のGateway・Portal更新は上表の入口を使います。計画時に保存済みの基盤記録を利用できます。通常の反映では `--execute` を付け、対象環境の入力と稼働中の基盤を照合します。APIM の更新対象は[今回の資材と Azure 上の定義の差分](apim.md#apiポリシー購読を変更する)で決まります。

従来の基盤でモデルも配備した環境では、計画時に `state/latest.json` のモデル一覧を参照できます。通常の計画では基盤記録や Foundry の配備一覧が不足する場合に Azure へ照会します。記録の破損や環境の不一致で停止した場合は、保存先と対象を確認してください。通常の反映では Gateway と Portal が現物の配備一覧を照合します。

アプリ配備の入口 `deploy_gateway.py` と `deploy_portal.py` で `--deployment-name` を明示すると、計画時も指定した成功済み基盤配備の出力をAzureから読み取ります。この指定はアプリ配備に使います。

Gatewayは、採用時のBrokerイメージ作成・DB／CM配備・SQL初期化・起動確認の後に、API・Product・ポリシー・WAFを反映します。Portalはイメージ作成・DB／権限・SQL初期化を経て同じContainer Appを更新し、公開`/api/health`を確認します。イメージは `build` の一時Linux VMで作成し、Private Endpoint経由で非公開ACRへ登録します。確認済みのソースとdigestが一致する場合は既存のビルド結果を再利用します。

更新前に、対象revision、params・非秘密の設定hash、現在のアプリrevision・digest、必要なDBバックアップ、API／ポリシーの変更点を記録します。SQL初期化・migration失敗時はアプリや後続APIの公開へ進みません。復旧は原因を直して同じ入口を再実行し、自動ロールバックが完了したものとして扱いません。

構築入力へ戻す基盤変更は、NSG・UDR・APIMホストと証明書・外向き許可の現在値を確認し、次回配備の入力に反映してください。企業ネットワーク変更時は[ハブ接続手順](../tips/hub-spoke.md)も確認します。変更後の公開API実行・Portalログイン・本人接続・ログ到達は [動作テスト](../testing/integration-tests.md)で別途確認します。Gatewayの`status: deployed`は業務APIの`runtimeVerified`を合格へ変更するものではありません。

API・Product・WAFを変更する場合は[APIMの運用](apim.md)を確認してください。

## 稼働中の Credential Broker で CM の実装だけを更新する

既存のアプリと両ジョブが正常で、ビルド対象の差分が `credential_broker/cm.py` だけのときに使います。内容をレビューして、既存の SQL スキーマ、権限、接続設定で動くことを確認します。初回配備、SQL や設定の更新には、通常の Gateway 配備を使います。

CM 単体の更新では Broker の `FOUNDRY_RESPONSES_CATALOG` を保持します。この設定がない旧版には先に通常の Gateway 配備が必要です。モデルの追加・廃止後は [Responses の一覧を同期](foundry.md#responsesの一覧を同期する)します。

同じチェックアウトで両版の Git コミットと保護されたビルド記録を用意します。旧版は、稼働中に `OperationContext.record` で保存した種類 `broker-previous-build` の記録を明示します。`build` に旧ビルド記録、`applicationRevision` に当時の正常なリビジョン名が必要です。新版は `state/credential-broker-build.json` です。異なる環境の記録をコピーしたり、欠けた記録を推測で作ったりしません。

```sh
python3 -B scripts/operations/broker_cm_update.py \
  --config "$DEPLOY_PARAMS_FILE" \
  --previous-build "$DEPLOY_LOCAL_DIRECTORY/state/operations/<PREVIOUS_BUILD_RECORD>" \
  --previous-commit '<PREVIOUS_COMMIT>' --target-commit '<TARGET_COMMIT>'
```

コミットは両方とも40桁の完全な ID を指定します。計画時も Azure から読み取り、ソース、ビルド記録、ACR の世代、最新の SQL 移行成功記録、実行中のジョブの有無、設定、稼働版とヘルスチェックを照合します。記録が不足する場合や、圧縮環境の違いなどで照合できない場合は停止します。

`planned` を確認したら同じ引数に `--execute` を追加します。SQL 初期化ジョブの定義、定期照合ジョブの定義、アプリの順にイメージを更新します。ジョブの手動起動、SQL への権限付与、APIM や Portal の配備は行いません。切り替え中に本人接続が一時中断することがあります。

中断時は `state/operations/` の開始記録と Azure の現状を確認します。自動ロールバックはありません。開始記録を保存済みの場合は、同じ計画に `--resume` を追加し、一致を確認してから `--resume --execute` で未反映分のみを更新します。`ready` はアプリと両ジョブのイメージ、新しいリビジョンの正常性と配信先を確認した状態です。本人接続と Graph の応答は別途試験します。

## 基盤の事前確認を個別に実行する

個別の確認や切り分けが必要な場合は、構築対象の params を指定し、配備先のテナントとサブスクリプションに Azure CLI でログインして実行します。 [実行フォルダ・入力とログインの手順](../setup/05-build-infra.md#5-1-実行フォルダと入力を確認する)

### リソースプロバイダーの登録

サブスクリプションで未登録のリソースプロバイダーを登録し、登録中のものは完了を待ちます。登録要求を送ったプロバイダーと登録済みの一覧を JSON で出力します。

```sh
python3 scripts/deployment/lifecycle.py register-providers --config "$DEPLOY_PARAMS_FILE"
```

日本語の監視メール用の `Microsoft.Communication` は、保護された入力の `monitoring.notificationSettings.phase` が `prepare`、`link`、`live` のいずれかの場合に登録対象に加わります。`azd up` と単独実行で条件は同じです。登録だけではメールサービスやDNSレコードは作成されません。[送信ドメインの検証手順](../setup/07-notification-dns.md)

一時LinuxワーカーとWindows管理VMのホスト暗号化に使う `Microsoft.Compute/EncryptionAtHost` は、`azd up` の `preprovision` が登録状態を確認して必要時に登録し、Computeプロバイダーに反映します。待機が合計30分を超えた場合や権限不足で止まった場合は、対象サブスクリプションの機能とプロバイダーの登録状態を確認します。

### 容量の事前確認

必要なプロバイダーの登録後に、VMのSKU・イメージ・利用枠とBroker SQLのゾーン冗長の可否を読み取ります。

```sh
python3 scripts/deployment/lifecycle.py capacity --config "$DEPLOY_PARAMS_FILE"
```

結果は `.local/<environment>/state/capacity.json` に保存されます。`status: verified` は確認時点の条件を満たしたことを示します。検査を止めた理由は `issues` で確認できます。Foundry のモデルと利用枠は[個別配備の計画](../tips/foundry-model-deployment.md#計画と配備)で確認します。

## アプリ配備の途中で失敗した場合

1. 終了した工程・終了コード・配備記録と、現在のAzure上の状態を確認する。
2. 同じ環境の params と手元にある配備記録を保持して原因を修正する。SQLやイメージ構築の失敗を飛ばさない。
3. Gatewayで停止した場合はGatewayを再試行し、その成功後にPortalを実行する。Portalで停止した場合はPortalの専用コマンドから再開できる。
4. アプリの稼働・公開ヘルス・イメージdigestと、変更対象の業務動作を確認して記録する。

**APIM の通常更新が止まった場合**

Azure の処理が終了したことを確認し、`state/gateway-api-changes.json` にある変更予定と実際の API・ポリシー・製品への所属を照合します。競合した管理者の変更や共有先があれば、所有者と今回の入力を確認します。原因を解消したら通常コマンドを再実行します。適用済みの変更は保持され、今回の資材との残りの差分を再計算します。通常更新では前回の `state/gateway-api-source.json` の欠落や内容の不一致だけで停止しません。作成済みファイルの保存先と権限は確認します。

**以前に中断した閉鎖配備を再開する場合**

同じ API 範囲の ARM 配備が `Failed` になり、その配備の `state/gateway-api-closed-stage.json` が残っている場合に限り、次のコマンドを使います。中断時のコード・params・基盤の配備記録と、前回成功時の `state/gateway-api-source.json` が必要です。Azure の配備履歴・テンプレート・APIM のポリシー・ルーティング・製品を照合し、社員向け製品の所属が空のままであることを確認してから、API 配備と Gateway の WAF 設定を再開します。

```sh
python3 -B scripts/deployment/deploy_gateway.py --config "$DEPLOY_PARAMS_FILE" --execute --resume-closed-stage
```

初回配備で APIM の子資源が部分的に作成された場合や、閉鎖配備の記録と現物を照合できない場合は、自動再開を停止します。開始記録を作り直したり、別の環境の記録を使ったりせず、Azure 側の操作と保護記録から復旧範囲を確認します。反映後は [第17章](../setup/17-verify-deployment.md) に従い、対象経路の通信・認証・監査を確認します。
