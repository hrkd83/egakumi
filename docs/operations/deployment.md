# 構築後の更新と配備の再開

## 同じ環境を更新する

運用移行後は[管理VMから配備する](management-vm-access.md#管理-vm-から配備する)に沿って本人で接続し、維持管理資料の最新版を取得して[対象環境と記録](common.md)を確認します。変更を反映したら[新しい世代として保管・照合](maintenance-records.md)します。通常の `azd up` や個別配備で[構築用の一時許可](construction-access.md)を再開しません。

| 変更対象 | 実行する入口 |
| --- | --- |
| 共通基盤の設定 | [WAF・外向き通信・監視・容量](platform-settings.md)から対象を選び、変更後に現物と構築入力を合わせます |
| Foundryのモデル | 標準候補の作成と増枠は[Foundryモデルの個別配備](../tips/foundry-model-deployment.md)。[手動の容量変更](foundry.md#容量だけを変更する)・[版の変更](foundry.md#版変更新規配備を明示する)は配備ごとに行う |
| Gatewayのみ | `python3 -B scripts/operations/release.py --component gateway --config "$DEPLOY_PARAMS_FILE"`で計画を確認し、`--execute`で反映 |
| PII 専用中継と Responses WebSocket | [段階的な切替](#pii-専用中継と-responses-websocket-を切り替える)に従い、初期鍵、専用 ACA、REST 接続を順に確認して反映。利用する場合は続いて WebSocket を開通 |
| Portalのみ | `python3 -B scripts/operations/release.py --component portal --config "$DEPLOY_PARAMS_FILE"`で計画を確認し、`--execute`で反映 |
| 両アプリを順に更新 | `python3 -B scripts/operations/release.py --component all --config "$DEPLOY_PARAMS_FILE"`で計画を確認し、`--execute`でGateway→Portalを実行 |
| 監視ダッシュボード | [第17章](../setup/17-deploy-dashboard.md)で定義と参照先を確認し、差分があれば個別に反映。監視対象の追加や SKU・スケール設定の変更後にも確認 |

運用時のGateway・Portalの反映は、管理VMで対象SQL Private Endpointの名前解決と到達を確認し、DBA本人が行います。Azure CLIの本人セッションとODBC Driver 18、配備用Pythonの`pyodbc`を用意します。 [Gateway配備](../setup/15-deploy-gateway.md) · [Portal配備](../setup/16-deploy-portal.md)

初回構築は[第01章](../setup/01-prerequisites.md)から同じローカルPCで進めます。[第05章の基盤構築](../setup/05-build-infra.md)、[構築結果](../setup/06-verify-infra.md)、[Azure Monitorの通知先](../setup/07-notification-recipients.md)、[標準メールの受信](../setup/08-notification-test.md)を確認します。受信試験が保留中でも第09〜13章へ進めます。[第14章のFoundry配備](../setup/14-deploy-foundry.md)でモデルを配備し、PII 専用中継、Gateway、Portal の順に配備します。[第17章](../setup/17-deploy-dashboard.md)で監視ダッシュボードを配備し、[第18章](../setup/18-verify-deployment.md)の冒頭で維持管理資料を保管して一時許可を閉じます。その後、アプリと監視の受入状況を照合します。 [監視の受入試験](../testing/notification-alerts.md)

構築後のGateway・Portal更新は上表の入口を使います。計画時に保存済みの基盤記録を利用できます。通常の反映では `--execute` を付け、対象環境の入力と稼働中の基盤を照合します。APIM の更新対象は[今回の資材と Azure 上の定義の差分](apim.md#apiポリシー購読を変更する)で決まります。

従来の基盤でモデルも配備した環境では、計画時に `state/latest.json` のモデル一覧を参照できます。通常の計画では基盤記録や Foundry の配備一覧が不足する場合に Azure へ照会します。記録の破損や環境の不一致で停止した場合は、保存先と対象を確認してください。通常の反映では Gateway と Portal が現物の配備一覧を照合します。

アプリ配備の入口 `deploy_gateway.py` と `deploy_portal.py` で `--deployment-name` を明示すると、計画時も指定した成功済み基盤配備の出力をAzureから読み取ります。この指定はアプリ配備に使います。

Gatewayは、採用時のBrokerイメージ作成・DB／CM配備・SQL初期化・起動確認の後に、API・Product・ポリシー・WAFを反映します。Portalはイメージ作成・DB／権限・SQL初期化を経て同じContainer Appを更新し、公開`/api/health`を確認します。イメージは `build` の一時Linux VMで作成し、Private Endpoint経由で非公開ACRへ登録します。確認済みのソースとdigestが一致する場合は既存のビルド結果を再利用します。

更新前に、対象revision、params・非秘密の設定hash、現在のアプリrevision・digest、必要なDBバックアップ、API／ポリシーの変更点を記録します。SQL初期化・migration失敗時はアプリや後続APIの公開へ進みません。復旧は原因を直して同じ入口を再実行し、自動ロールバックが完了したものとして扱いません。

構築入力へ戻す基盤変更は、NSG・UDR・APIMホストと証明書・外向き許可の現在値を確認し、次回配備の入力に反映してください。企業ネットワーク変更時は[ハブ接続手順](../tips/hub-spoke.md)も確認します。変更後の公開API実行・Portalログイン・本人接続・ログ到達は [動作テスト](../testing/integration-tests.md)で別途確認します。Gatewayの`status: deployed`は業務APIの`runtimeVerified`を合格へ変更するものではありません。

API・Product・WAFを変更する場合は[APIMの運用](apim.md)を確認してください。

## PII 専用中継と Responses WebSocket を切り替える

[第15章の個別配備](../setup/15-deploy-gateway.md#pii-relay)と[個別配備 CLI](../../apps/pii-relay/deploy/README.md)に従います。専用中継、Gateway、カタログ同期のコマンドは `--execute` なしで計画を確認し、同じ引数に `--execute` を付けて反映します。

初回構築では全環境で手順 1〜3 を実行します。Responses WebSocket を使う場合は手順 4〜6 に進みます。更新や中断後の再開では、現在の配備を確認し、変更のある段階から進めます。

| 順序 | 操作と次へ進む条件 |
| --- | --- |
| 1. 基盤 | [専用サブネット](../reference/configuration/parameters.md)を用意します。WebSocket を採用する場合は内部パスの競合がないことを確認し、初回の基盤配備で `gateway.responsesWebSocketEnabled=true` にして監査中継の転送を準備します。 |
| 2. 専用中継 | Foundry の配備後、第15章の手順 6-1 で `--stage keys`、`--stage app`、`--stage rest` を順に実行します。専用 ACA の稼働、APIM の内部バックエンド、TLS と Key Vault 参照を確認します。 |
| 3. REST の公開と確認 | 第15章の手順 4 で Gateway を配備し、手順 5 で本人接続を試験します。手順 6-2 でマスキング、許可された検査の省略、検査失敗時の送信停止と SSE の逐次転送を確認します。 |
| 4. WebSocket | 社員向けの明示的なトークン上限がある場合は HTTP/SSE を維持します。開通する場合は Responses の HTTP 経路と監査中継の準備を確認し、`--stage websocket` を実行します。接続先を閉じた状態で認証、Product 所属、PII と監査の稼働版を照合し、最後に APIM で開通します。既に開通している場合は照合のみ行います。 |
| 5. 実通信 | 実経路で HTTP 101、差分送信、切断後の文脈再送、PII 検査、本文監査を[受入条件](../reference/architecture/responses-websocket-and-pii.md#4-配置容量受入条件)に照らして確認します。 |
| 6. カタログ | 受入後、Portal 本体と Broker が稼働していることを確認し、[Responses の一覧を同期](foundry.md#responsesの一覧を同期する)します。新規構築では第16章で Portal 本体を配備してから同期します。Codex 向けの `prefer_websockets` とクライアント側の接続設定を確認します。 |

**既存環境を更新する前に**、公開済みの対象操作がすべて専用中継を使っていることを確認します。旧式の画像生成ポリシーで操作側の固定 URI が内部 URI を上書きする場合など、未移行の経路があれば通常更新を止め、対象の API とリビジョンの移行を別途計画します。

**中断時の復旧**では、実行中の配備がないことを独立した管理経路で確認します。初期鍵は[作成時の世代の照合](../../apps/pii-relay/deploy/README.md#初回の鍵の作成と中断時の扱い)に従います。REST は API 単位で転送先と URI をまとめて変更します。更新途中で停止した場合は対象ごとの転送経路を確認し、同じ設定での再実行で未反映分を適用します。複数の API 全体が同時に切り替わる保証はありません。

**WebSocket の停止と権限の縮小**では、WebSocket API が配備済みなら `--stage websocket-stop` で新規接続を先に停止します。停止後に Broker と Portal 本体が両方稼働している場合だけ、カタログを同期して案内を解除します。既存接続の終了と HTTP/SSE の動作を確認します。開通と停止は専用 API の ETag を照合し、接続先だけを変更します。更新競合や応答消失時は稼働中の接続先を読み戻してから再計画します。監査中継の転送準備を維持すれば、再開に `azd up` は不要です。

通常の Gateway 更新では、専用 API `core-responses-ws` と本人認証用の専用 Product `core-responses-relay-users` の関連付けを自動で削除しません。HTTP 側の公開範囲を縮小するときは、専用 Product と購読用の `released-apis` についても所有と対象を確認し、不要になった専用 API の関連付けだけを別途解除します。

再開時は手順 4 の計画で、HTTP 側の公開範囲、専用 API の Product 所属、`onHandshake` の許可設定を照合します。以前の許可設定が残るなどの不一致で停止した場合は、受付を停止したまま対象の関連付けとポリシーを確認し、整合を取ってから再計画します。HTTP/SSE は停止中も専用中継を使います。必要に応じて[専用アプリを互換性のある版に戻します](../../apps/pii-relay/deploy/README.md#アプリの更新と切り戻し)。

### 移行後に Broker の入力検査用権限と通信規則を整理する

新規構築ではこの作業は不要です。旧版から更新する場合、基盤の増分配備では旧割り当てや NSG 規則を自動回収できません。旧規則が残っていると NSG の検査で停止するため、次の `azd up` や第18章に進む前に第15章の個別配備と以下の回収を済ませます。公開中の対象操作がすべて専用中継を通り、更新後の Broker が正常に起動していることを確認してから、次の項目を照合します。

| 対象 | 回収する条件 |
| --- | --- |
| 言語用 Foundry アカウント | Broker 実行 ID への `Cognitive Services Language Reader` の直接割り当て |
| 検査記録用 Cosmos DB | `receipts` コンテナーで Broker 実行 ID に割り当てた `PII receipt reader and writer` のデータロール |
| Broker サブネットの NSG | 送信 226 `allow-pii-https-egress`。Broker から言語用 Foundry と検査記録用 Cosmos DB の Private Endpoint への TCP 443 |
| Private Endpoint サブネットの NSG | 受信 241 `allow-broker-pii-https-ingress`。上記の Broker から同じ宛先への TCP 443 |

所有者、割り当ての主体・スコープ、通信規則の所属・方向・送受信先を確認し、対象と一致したものだけを回収します。共有のデータロール定義、検査記録、専用中継と APIM の権限を残します。特に **APIM の NSG の送信 242 `allow-pii-https-egress` は専用中継の内部 VIP 宛のため維持します**。不一致があれば作業を止めて依存先を確認します。回収後は有効な割り当てと[専用中継の通信規則](network-security-groups.md#pii-relay)を読み戻し、本人接続、入力検査、モデル応答を再確認します。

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

`azd up` の `preprovision` は、日次点検用の Grafana ダッシュボードに必要な `Microsoft.Dashboard` を含め、[基盤で使うリソースプロバイダー](../../scripts/deployment/lifecycle.py)の登録状態を確認します。対象のサブスクリプションで未登録のものを登録し、登録中のものは完了を待ちます。

次のコマンドで同じ登録処理を個別に実行できます。登録を要求したプロバイダーと登録済みの一覧を JSON で出力します。この操作ではダッシュボード自体は作成しません。

```sh
python3 scripts/deployment/lifecycle.py register-providers --config "$DEPLOY_PARAMS_FILE"
```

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

初回配備で APIM の子資源が部分的に作成された場合や、閉鎖配備の記録と現物を照合できない場合は、自動再開を停止します。開始記録を作り直したり、別の環境の記録を使ったりせず、Azure 側の操作と保護記録から復旧範囲を確認します。反映後は [第18章](../setup/18-verify-deployment.md) に従い、対象経路の通信・認証・監査を確認します。
