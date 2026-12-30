# PII 専用中継のアプリ配備

[通信経路と受入条件](../../../docs/reference/architecture/responses-websocket-and-pii.md)に従い、認証後の専用中継を APIM 切替前に準備する。入口は [deploy_pii_relay.py](../../../scripts/deployment/deploy_pii_relay.py)。[アプリ](main.bicep)と [APIM の接続設定](../../api-gateway/deploy/pii-routing.bicep)を `rg-<stem>-svc` に配備し、実行 ID とイメージ取得 ID を `rg-<stem>-id` に作成する。

## 事前確認

- 基盤の `piiPlatform`、専用サブネット、内部環境、名前解決、APIM からの NSG 規則、送信先の Private Endpoint を確認する。両方の Key Vault へ接続できることを確認する。
- 非公開 ACR と既存の一時ビルド VM の構築条件を確認する。Ubuntu 24.04 で Docker と Buildx を用意し、BuildKit のシークレットとして VM の信頼済み CA をビルド中だけ渡す。実行イメージに CA ファイルを追加しない。イメージの取得 ID には `pii-relay` リポジトリの読取りだけを付与する。
- API 用 Key Vault に `core-pii-ingress-key`、アプリ用 Key Vault に `core-pii-receipt-key` を用意する。入口認証には印字可能な空白以外の ASCII で 32〜256 文字、検査記録には 32 バイト以上の別の乱数を使う。Broker の認証鍵は流用しない。テンプレートは両シークレットを既存参照し、値を作成・更新・出力しない。APIM の入口認証用の Named Value と専用中継には同じ入口鍵を設定する。
- 検査記録の Cosmos DB には基盤が設定した `receipts` コンテナーと専用データロールを使用する。照合鍵の移行に伴う再検査で Language への要求が増えるため、切替前に容量を測定する。

## 個別配備の実行

[対象環境と記録](../../../docs/operations/common.md)に従い、リポジトリのルートで `DEPLOY_PARAMS_FILE` に選択環境の `.local/<environment>/params.local.json` を指定する。本人の Azure CLI セッションと Bicep が必要。アプリの配備では、両方の鍵が有効になっていることを管理プレーンのメタデータで確認する。値は取得しない。

各段階で先に `--execute` なしで実行する。Azure の現在の依存先を読み取り、構成と、Bicep を使う段階ではテンプレートを確認する。この時点では鍵やイメージの作成、Azure の書込み、配備記録の更新は行わない。反映するときは同じコマンドに `--execute` を付ける。次の例は初回の鍵の準備とアプリの配備を示す。

```sh
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage keys
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage keys --execute
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage app
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage app --execute
```

| `--stage` | 実行前の状態 | `--execute` の処理 |
| --- | --- | --- |
| `keys` | 基盤の両 Vault を確認済み。初回作成は `gateway.piiRelayEnabled=false` で、専用 ACA と APIM の入口鍵参照が未作成のときだけ | 有効な既存鍵を保持し、不足分だけ個別に生成して作成する。対象と世代タグを読み戻す |
| `app` | 基盤と 2 つの鍵を準備済み | 同じソースと ACR のビルド結果を再利用するか、許可されたファイルだけを一時 VM へ渡し、検査後に登録する。ID、権限、専用 ACA を配備し、稼働中のイメージを照合する |
| `rest` | 専用 ACA が Ready。業務 API の公開前でも準備できる。公開済みの環境へ初めて導入する場合は Gateway の共通認証と画像生成操作を先に更新する | APIM の名前付きの値と内部バックエンドを準備する。対象 API は次の Gateway 配備で専用中継に接続する |
| `websocket` | 両設定が有効。Responses の HTTP 経路を専用 ACA へ切替済み | 専用 API の接続先を閉じたまま、認証ポリシーと Product 所属を準備する。監査中継を含めて照合し、接続先だけを更新して開通する。既に開通している場合は照合のみ行う |
| `websocket-stop` | 専用 WebSocket API が配備済み | APIM の新規接続を閉じる。PII 中継、Foundry の稼働や監査中継の再配備は不要。確立済みの接続は別途終了を確認する |

`rest` と `websocket` では `publishApis=true` が必要。新規構築では `gateway.piiRelayEnabled=false` のまま `keys`、`app`、`rest` を順に実行し、`true` にして Gateway を初回配備する。WebSocket を使う場合は REST の受入後に両設定が有効なことを確認し、`websocket` を実行する。既存環境への初導入や切り戻しは[切替手順](../README.md#段階的な切替)に従う。

実行時は選択環境の共通ロックを取得する。`app`、`rest`、`websocket` の新規配備後の照合に成功すると、同じ環境の `state/pii-<stage>-deployment.json` に `targetVerified=true` と `runtimeVerified=false` を記録する。途中で停止した場合は今回の ARM 配備と稼働状況を確認し、進行中の配備が完了してから、現在の設定を維持して必要な段階から再実行する。

## 初回の鍵の作成と中断時の扱い

鍵の作成には選択した Vault のシークレットを管理プレーンから作成できる権限が必要。既存鍵の値は取得しない。無効、有効期間外、所有の不一致、専用 ACA や APIM の参照が残った状態での欠損は自動修復しない。別の端末やポータルからの同時作成を避ける。論理削除中は既存鍵の回復を検討し、自動で完全削除しない。

`keys` は初回作成の送信直前に対象と世代だけを選択環境の `state/pii-key-pending.json` に保護して記録する。鍵の値は記録しない。作成が確認できた場合や要求が明示的に拒否された場合にこの一時記録を取り除く。応答が失われた場合は、同じ計画を実行して世代の一致を確認する。一致した場合は次の `--execute` で未完了の処理から再開できる。確認できないときは記録を保持し、Azure の操作状況と Vault のメタデータを照合する。再発行やローテーションにこのコマンドを使わない。

## アプリのテンプレート入力

CLI は現在の基盤から接続先を取得する。CPU、レプリカ数、スケール判定にはテンプレートの既定値を使用する。業務規模での推奨値は負荷試験後に決める。

| 入力 | 指定する値 |
| --- | --- |
| `stem` | 基盤と同じ環境名と製品名をハイフンで結合した値 |
| `platform` | 基盤の出力 `piiPlatform` |
| `apimPrefix` | 基盤で選択した APIM 専用サブネットの IPv4 CIDR |
| `imageDigest` | ACR の SHA-256 ダイジェスト |
| `grantCreativeModelsAccess` | FLUX を使う場合に `services.grantApimFoundryModelsAccess` と合わせて有効化。既定は無効 |
| `cpu` | 1〜4 vCPU。メモリは 1 vCPU 当たり 2 GiB |
| `minReplicas` / `maxReplicas` | 既定は 1〜2。更新時に共存するリビジョンとサブネットの容量も考慮する |
| `concurrentRequests` | HTTP のスケール判定目標。既定は 10。CPU 70%、メモリ 75% も初期のスケール判定に使う |

## 切替前の確認

初回は `svc` と `id` の各グループの所有タグを照合し、ID、権限、アプリの順に配備する。ロール割当ての作成後、各サービスで権限が有効になるまで時間がかかる場合がある。ACR から取得できない場合は取得 ID のリポジトリ条件を、Key Vault の参照に失敗した場合は実行 ID の各シークレットへの権限を確認し、反映後に同じ入力で再実行する。

内部環境の HTTPS 入口は APIM サブネットだけを許可する。コンテナーは 8080 番ポートで待ち受ける。`GET /healthz` はプロセスの起動確認に使い、Language、Cosmos DB、推論 API、入口鍵の動作は別途確認する。

出力の `applicationId`、`backendHost`、`ingressSecretUri` を対象の構成と照合する。APIM の切替、既存の Broker からの PII 権限の撤去、不要になったロール割当ての削除はこのテンプレートでは実行しない。専用経路の受入後に対象を照合して切り替える。

## アプリの更新と切り戻し

切り戻す場合は既知のダイジェストが ACR に残っていることと、現行の APIM・環境変数・検査記録に旧イメージが対応することを確認する。`--stage app --image-digest "$PII_IMAGE_DIGEST"` を指定して計画を確認し、同じ指定に `--execute` を加えて再配備する。値の形式は `sha256:` に続けて小文字の 16 進数 64 桁。明示時はイメージ作成を省略し、既存の ID と Key Vault 参照先を維持する。最新リビジョンが Ready になった後に通信とマスキングを再確認する。

鍵の参照 URI はバージョンを固定しないため、イメージを戻しても鍵の値は戻らない。増分配備で `grantCreativeModelsAccess` を無効に戻しても、既存の Cognitive Services User 割当ては残る。FLUX の利用を終了するときは、対象の実行 ID と creative アカウントを確認して該当の割当てだけを別途撤去する。
