# PII 専用中継

[設計と受入条件](../../docs/reference/architecture/responses-websocket-and-pii.md)に基づく内部向けサービス。APIM が認証・認可した要求だけを処理する。監査用の本文コピーは APIM 前段の[監査中継](../gateway-audit/relay/README.md)が担当する。

## 転送する操作

| APIM が選んだ操作 | 内部入口 | 転送先 |
| --- | --- | --- |
| Responses と Chat Completions | `POST /internal/pii/responses-create`、`chat-completions` | 言語用 Foundry |
| 画像生成 | `POST /internal/pii/image-generate`、`flux2-flex-generate`、`flux2-pro-generate` | 画像用 Foundry |
| Responses WebSocket | `GET /internal/responses-ws` と Upgrade | 言語用 Foundry の Responses WebSocket |

REST の各操作は共通の `/internal/pii/` に操作 ID を付ける。`X-PII-Masking: false` が許される場合も同じ操作は必ず専用中継を通る。画像編集と音声 WebSocket は既存経路を維持する。APIM が指示する検査方針は接続中固定する。専用中継は入口鍵、主体、検査方針、期限の欠落や重複を拒否する。Foundry への要求は固定パスと専用マネージド ID で作り、入口側のヘッダー、Cookie、クエリを引き継がない。

REST と WebSocket は同じ [抽出・検査・置換処理](pii_relay/masking.py) を使う。検査済みの断片を再利用し、検査が完了しなければ転送を停止する。PII 検査対象の Chat と画像生成は本文 4 MiB まで。Responses は REST で 500 MiB、WebSocket は中継の 1 メッセージにつき 32 MiB を上限とする。経路上のサービスにも個別の制約がある。読み込み中と検査中の入力サイズには合計予算を設ける。JSON 展開や置換に必要なメモリは入力より大きくなり得るため、実経路でのサイズ試験とメモリ計測が必要。

WebSocket は上流接続に成功した後に 101 を返す。生成中の `response.inject` は実行中の応答 ID と照合し、関数結果を処理する。`response.create` は保存を無効にする。マスキング有効時は両イベントに含まれる入力をウォームアップから検査する。同じ接続内の直前の成功 ID だけを次回の `previous_response_id` に使える。ID の不一致は `previous_response_not_found`、接続期限は `websocket_connection_limit_reached` を返す。上流が返したエラーはそのままクライアントへ渡す。自動で推論を再実行しない。

### PII の検査記録

[検査結果の再利用](pii_relay/pii_reuse.py)では、APIM で検証した主体、検査規則の版、言語、テキスト断片の一致を鍵付きハッシュで照合する。本文は保存しない。メモリまたは Cosmos DB の記録を使い、検出がゼロ件だった結果も再利用する。必要な検査が未完了なら推論先へ転送しない。

`PII reuse` ログは検査のまとまりごとに、断片数 `total`、重複を除いた数 `unique`、メモリ再利用 `l1_hits`、Cosmos DB 再利用 `db_hits`、他の処理の結果待ち `in_flight_hits`、新規検査 `new_documents` を記録する。Responses の長い要求は複数のログに分かれる。マスキングを省略した要求には新しい検査記録を作らない。

### Responses の画像上限

REST と WebSocket は PII マスキングの設定にかかわらず[同じ画像の保持条件](../../docs/reference/gateway/apim-policy-catalog.md#responsesの入力画像)を適用する。50 枚までは省略しない。50 枚を超えたら、入力順で最後に画像を含むメッセージまたはツール結果 1 件の全画像を残し、それより前の添付画像と通常のツール画像は、省略したことを示すテキストに置き換える。専用形式の `computer_screenshot` は常に保持する。

WebSocket では `previous_response_id` で参照する文脈に含まれる画像の枚数に、今回の `response.create` と生成中の `response.inject` の画像枚数を加える。例えば、通常画像が累計 50 枚に達した後、差分の `response.create` でさらに 1 枚届いた場合、過去の画像を取り除くために `previous_response_not_found` を返して接続を閉じる。クライアントが再接続して旧 ID なしで文脈全体を再送したら、同じ保持条件とマスキング方針を適用する。次の差分は新しい応答 ID で継続できる。

最後の画像付き項目と保護対象だけで上限を超える場合や、生成中の `response.inject` で既送の画像を取り除く必要が生じた場合は、`RESPONSES_IMAGE_LIMIT_EXCEEDED` で拒否する。

### 割り込みと終了

`response.interrupt` の後も、Foundry が処理中と同じ ID の `response.completed` で `status=completed` を明示した場合は差分送信を続けられる。キャンセル、失敗、未完了の応答や異なる接続の ID は引き継がない。

コンテナーは `python -B -m pii_relay.server` で起動する。Uvicorn の受付停止時に待機中の接続を閉じ、入力検査中や生成中の接続ではその応答の終端まで最長 20 秒待ってから Close 1012 を送る。認証期限は延長しない。停止猶予を超えた検査の結果から新たな推論を開始しない。すでに送信した推論が上流で停止したかは、切断だけでは判断できない。

診断ログの `PII Responses WebSocket closed` には終了理由と分類済みの詳細だけを記録する。`reason=shutdown` の場合、`detail=idle` は待機中、`terminal` は終端の転送後、`timeout` は終了待ちの時間切れを表す。`previous_response_not_found` を中継が返した場合は `reason=rejected` とし、画像履歴の調整は `detail=image_history_refresh`、ID の不一致は `detail=previous_response_not_found` で区別する。上流が返した場合は `reason=upstream_error` を記録する。

## 段階的な切替

1. [構築入力](../../docs/reference/configuration/parameters.md)に専用サブネット `network.subnetPrefixes.pii` を指定し、基盤を準備する。WebSocket も採用する場合は内部パスの競合がないことを確認し、初回の `azd up` から `gateway.responsesWebSocketEnabled=true` で監査中継の転送を準備する。
2. Foundry の配備後、[第15章の手順 6-1](../../docs/setup/15-deploy-gateway.md#pii-relay) で [個別配備の手順](deploy/README.md)に従う。`--stage keys` で専用の鍵を用意し、`--stage app` で専用 ACA を配備する。`--stage rest` で APIM の名前付きの値と内部バックエンドを準備する。
3. 第15章の手順 4 で Gateway を配備し、手順 5 で本人接続を試験する。手順 6-2 でマスキング、許可された検査の省略、検査失敗時の送信停止、SSE の逐次転送を確認する。
4. WebSocket を使う場合は手順 6-3 で `gateway.responsesWebSocketEnabled=true` と Responses の REST 経路を確認し、`--stage websocket` を実行する。APIM の接続先を閉じた状態で認証、Product、監査中継、PII 専用 ACA を確認し、最後に開通する。開通済みなら照合だけを行う。APIM は接続時に回数制限を適用する。社員向けの明示的なトークン上限がある場合は HTTP/SSE を維持する。
5. WebSocket の開通後に接続、差分、切断後の再送、監査を実経路で試験する。監査本文は方向別の JSON 配列で保管し、音声本文を含めない。受入後、Broker と Portal 本体の稼働を確認して[手順 6-4 のカタログ同期](../../docs/setup/15-deploy-gateway.md#responses-catalog)を行う。新規構築では第16章で Portal 本体を配備してから同期する。クライアント側の WebSocket 設定は別途管理する。

既存環境では、公開済みの対象操作が専用中継を使っていることを確認してから必要な段階を更新する。操作側で内部 URI を上書きする旧式の画像生成ポリシーが残る場合など、未移行の経路は通常更新を止める。

[WebSocket の停止と公開範囲の縮小](../../docs/operations/deployment.md#pii-専用中継と-responses-websocket-を切り替える)では、WebSocket API が配備済みなら `--stage websocket-stop` で新規接続を閉じる。Broker と Portal 本体が両方稼働している場合だけ、カタログを同期して案内を解除する。既存接続の終了と HTTP/SSE の動作を確認する。停止後も HTTP/SSE の対象操作には専用中継を使う。

## ローカル試験

Python 3.12 の隔離環境でこのディレクトリから実行する。検出器と接続先は合成データを使い、実際の Azure 資格情報は不要。通信試験はループバックに限定する。

```sh
python3 -B -m pip install -r requirements.txt
python3 -B -m unittest discover -s tests
```

Ubuntu でオンラインビルドを確認するときは、Docker と Buildx を用意し、同じディレクトリにローカルの wheel がない状態で実行する。BuildKit は依存パッケージを取得する間だけホストの信頼済み CA をマウントする。証明書の検証は有効なままにする。

```sh
DOCKER_BUILDKIT=1 docker build --pull --platform linux/amd64 \
  --secret id=build_ca,src=/etc/ssl/certs/ca-certificates.crt -t pii-relay:local .
docker run --rm --network none pii-relay:local python -B -m pip check
docker run --rm --network none --mount "type=bind,src=$PWD/tests,dst=/app/tests,readonly" \
  pii-relay:local python -B -m unittest discover -s tests
```

Azure での接続確立、権限の反映、負荷、再接続集中、監査の欠落・通知は別途受入試験で確認する。上記の専用アプリと APIM 接続の配備は独立した工程で、通常の `azd up` だけでは完了しない。
