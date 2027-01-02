# Responses WebSocket と PII 専用中継の設計

Responses、Chat Completions、対象の画像生成は、マスキングの有無にかかわらず APIM 後段の PII 専用中継を通る。Responses WebSocket は任意で、既定では HTTP/SSE を使う。[配備手順](../../../apps/pii-relay/README.md) · [API 契約](../gateway/api-contracts.md) · [APIM の処理](../gateway/apim-policy-catalog.md) · [本文監査](../audit/gateway-payload-audit-design.md)

## 検証状況と残る確認

- ローカルで専用中継の 40 件、監査中継と索引、APIM のハンドシェイクと REST 切替、ネットワーク、個別配備、カタログの合成試験を実施した。待機中の 5 接続を維持したまま別の 5 件を並行検査できた。
- ローカルのオンラインビルドでは、信頼済みの CA 証明書を BuildKit のシークレットとして依存パッケージの取得時だけ渡した。[Dockerfile](../../../apps/pii-relay/Dockerfile) はこの証明書を実行イメージにコピーしない。コンテナー内で専用中継の 40 件が通り、起動後に `GET /healthz` の成功を確認した。この確認はプロセスの起動までを対象とする。
- Codex CLI と模擬接続先で、直前 ID の参照失敗、接続期限、切断を個別に再現した。いずれも再接続後は旧 ID なしで質問とツール結果が届き、専用中継の検査処理で再度マスクできた。合成ツールの実行は各試験で 1 回だった。
- [Codex の7経路の比較](../../testing/codex-performance.md)では、合成資料を使った実経路で WebSocket の接続成立と、入力長ごとの応答時間を確認した。各応答での差分送信の成否は監査原本と未照合。
- Azure の一時 VM でのビルド、PII と監査の突合、切替と復旧、長時間接続と業務規模での負荷は未検証。配備とカタログ同期の照合は実行時点の確認であり、稼働中の変更を連続監視する機能は含まない。

## 1. 通信経路

監査中継は APIM の手前で要求と応答を複製する。APIM が認証と認可を済ませた後、PII 専用の Azure Container Apps（ACA）が対象の REST と Responses WebSocket の入力を共通の規則で処理する。応答は逆経路を通り、SSE と WebSocket のイベントは到着順に逐次転送する。

```mermaid
flowchart TB
    C["Codex・API クライアント"] -->|HTTPS / WSS| G["Application Gateway・WAF"]
    G --> F["Azure Firewall Premium"]
    F --> A["監査中継 ACA<br/>接続の振り分け・双方向の複製"]
    A -.->|対象本文を非同期送出| H["Event Hubs"]
    H -->|Capture| B["監査 Blob・WORM"]
    A -->|HTTP API / WebSocket API| M["APIM<br/>認証・認可・利用制御"]
    M -->|対象 REST / Responses WS| P["PII 専用 ACA<br/>入力検査・置換・上流接続"]
    M -->|音声系 WS| V["既存の音声サービス"]
    M -.->|本人接続が必要な操作| K["Credential Broker<br/>資格情報管理・本人接続"]
    P <-->|検査記録| D["Cosmos DB"]
    P <-->|未検査の原文断片と検出位置| L["Azure Language Text PII"]
    P -->|適用条件を満たした要求| R["Foundry 推論 API"]
```

| 経路 | 監査中継 ACA | APIM とその後段 |
| --- | --- | --- |
| 対象 REST・SSE | 通常の HTTP を転送し、対象の要求・応答を複製 | HTTP API が要求ごとに判定し、PII 専用 ACA へ。Responses は `store=false`、非 null の `previous_response_id` は受け付けない |
| Responses WebSocket | 正規の `GET /models/openai/v1/responses` と Upgrade を照合。専用の APIM WebSocket API に振り分け、101 成功後の双方向メッセージを複製 | APIM は接続時に判定。PII 専用 ACA が各入力を検査し、対応する上流 WebSocket に送信 |
| 音声系 WebSocket | 接続・終了・失敗を記録。音声、文字起こし、制御イベントの本文は採取しない | 既存の音声 API へ。PII 専用 ACA を経由しない |

公開側の Responses のパスは共通とし、通常の `POST` は HTTP API に渡す。音声系の判別には[登録済みの経路](../gateway/realtime-audio.md)を使う。対象外の WebSocket を本文監査へ自動追加しない。PII の対象 REST は現行の Responses、Chat Completions、対象の画像生成操作を引き継ぐ。

## 2. 認証・PII・監査の境界

- **APIM** は外部から申告された内部用の主体・適用判定ヘッダーを除去する。検証済みの主体、操作、許可した宛先とマスキング方針を、専用 ACA が APIM からの要求と確認できる経路で渡す。WebSocket のポリシー実行は `onHandshake` に限る。新規接続の頻度と推論ごとの利用量を区別する。
- **公開範囲** は Responses の HTTP API に合わせる。専用 API `core-responses-ws` の Entra 本人認証には専用 Product `core-responses-relay-users` を使い、通常の `core-entra-model-users` と所属を分ける。購読キーは対象 API が `released-apis` に属し、その Product の購読を使う場合に許可する。HTTP API 単体の購読では接続できない。APIM は接続後の各推論のトークン数を制限できないため、社員向けの明示的なトークン上限がある場合は HTTP/SSE を維持する。
- **適用方針** は対象 REST の現行契約を踏襲する。`X-PII-Masking` の未指定・`true` は有効。認証・認可を通過し、`false` が許される操作だけ省略する。不正値・複数値は拒否する。WebSocket は接続時に方針を固定し、変更時は再接続する。省略時も対象 API は専用 ACA を通る。
- **PII 専用 ACA** は マスキング有効時に対象欄の抽出、検査記録の照合、Language 呼び出しと置換を行う。既存の[検出条件](../gateway/pii-masking-categories.md)に従い、会話、指示、ツール引数・結果などの対象テキストを検査する。画像・ファイル・暗号化された値はテキスト検査の対象外。必須検査が未完了、置換後の JSON が不正、認証の有効期限切れの場合は推論先に送らない。
- **検査記録** は主体、検査規則の版、言語、断片の一致を条件にメモリと既存 Cosmos DB から再利用する。記録するのは照合値や検出位置等で、会話本文や応答状態は保存しない。未検査の原文断片は Language に渡す。記録の照合・保護用の鍵は Broker の共通認証鍵から分離し、移行時に照合できない断片は再検査する。
- **本文監査** はマスク前の入力と応答から認識可能な資格情報を除去する。監査コピーには一般の PII マスクを追加しない。WebSocket の分割メッセージを復元し、接続 ID、要求ごとの監査 ID、方向、連番、終端と欠落理由を記録する。要求と応答の対応を保ったまままとめて圧縮し、非同期で保管する。監査の欠落は通知し業務転送は継続する。受信・検査拒否・推論先への送信・監査保管の成否を別々に照合する。

## 3. 差分送信と再接続

WebSocket と `previous_response_id` は同時に導入する。下図はマスキング有効時の例。接続ごとに上流接続を 1 本維持し、同じ接続での生成は同時に 1 件とする。接続中に上流を別レプリカへ移さない。

```mermaid
sequenceDiagram
    participant C as Codex
    participant G as 監査中継・APIM
    participant P as PII 専用 ACA
    participant F as Foundry
    C->>G: WebSocket 接続要求
    G->>P: 認証済みの接続・適用方針
    P->>F: 上流 WebSocket を確立
    opt ウォームアップ
        C->>G: response.create（generate=false）
        G->>P: 指示・ツール定義等
        P->>F: 検査済みの入力
        F-->>C: 中継経由で応答 ID A
    end
    C->>G: 初回質問（A が有効なら A を指定）
    G->>P: 今回受信した入力
    P->>F: 検査済みの入力と有効な直前 ID
    F-->>C: 中継経由で応答 ID B
    C->>G: B と追加質問・ツール結果
    G->>P: 差分
    P->>F: B と検査済みの差分
    F-->>C: 中継経由で応答 ID C
    Note over C,F: 接続上限 60 分・切断・直前 ID の参照失敗・画像履歴の調整
    C->>G: 再接続・再認証
    G->>P: 新しい接続
    P->>F: 新しい上流 WebSocket
    C->>G: 旧 ID なしで現在必要な文脈を再送
    G->>P: 再送された入力全体
    P->>P: 画像の保持条件を適用し、検査記録を再利用して未検査分を検出
    P->>F: 検査済みの文脈（旧 ID なし）
    F-->>C: 中継経由で新しい応答 ID D
```

- **入力の検査**はウォームアップを含む `response.create` と、対応する `response.inject` の追加入力にも適用する。ID やツール呼び出しの対応は保持する。必須検査を適用できない入力イベントは転送しない。
- **接続中**は `store=false` を維持する。Foundry が同じ接続のメモリに保持する直前の応答だけを差分の参照先とする。クライアントから全量が届いた場合も受け付け、受信内容に検査を適用する。
- **画像の追加時**は `previous_response_id` で参照する文脈の画像と今回の入力を合算する。[50 枚の上限](../gateway/apim-policy-catalog.md#responsesの入力画像)を超え、参照先の画像を省略する必要がある場合、PII 専用 ACA は `response.create` を転送する前に `previous_response_not_found` を返す。再送時は最後に画像を含むメッセージまたはツール結果の全画像と専用形式のスクリーンショットを保持する。生成中の `response.inject` で既送の画像を省略する必要が生じた場合や、保持対象だけで上限を超える場合は `RESPONSES_IMAGE_LIMIT_EXCEEDED` で拒否する。
- **割り込み後**は、上流が処理中と同じ ID の `response.completed` で `status=completed` を明示したときだけ、その ID を保持する。キャンセルと失敗、未完了の ID は使えない。
- **復旧時**は `websocket_connection_limit_reached`、`previous_response_not_found`、切断を Codex が判別できるよう伝える。Codex が再接続し、圧縮済みなら圧縮後の文脈と最新の入力を送る。中継は旧 ID を消した差分だけを送らず、推論・ツールの再実行や監査ログからの会話復元もしない。HTTP/SSE への切替時は HTTP の規則を適用する。

### レプリカの縮小と終了

両中継は自動スケールと [ACA の既定の終了猶予](https://learn.microsoft.com/en-us/azure/templates/microsoft.app/2025-07-01/containerapps#template)（30 秒）を使う。PII 中継は停止通知後に新規受付を止め、待機中の接続を閉じる。検査・生成中の接続には最大 20 秒を割り当て、残りを接続や検査資源の解放に充てる。監査中継は Kestrel の通常の終了処理で既存の転送を待つ。強制終了や経路上の切断では応答や監査記録の一部が欠ける可能性がある。

再接続後は新しい応答 ID で差分送信に戻ることを確認する。縮小時の評価では、接続時間あたりの再接続回数、応答途中の切断、復旧までの時間、再送量を記録する。ツールの重複実行や監査欠落は再接続の頻度と分けて確認する。

監査中継は推論の終端を観測したかを `turnStatus`、要求・応答をどこまで採取できたかを方向別の `captureStatus` に記録する。通信中断と監査障害は併発し得る。終端イベントの前に接続が終わると `responses_ws_interrupted` を出し、監査処理の異常には `audit_loss` を出す。キュー投入、Event Hubs 受領、Blob 保存の確認を分ける。[調査時の判定手順](../../operations/gateway-audit-investigation.md#responses-websocket-の判定)

## 4. 配置・容量・受入条件

PII 専用 ACA は内部の Workload Profiles 環境を新設し、`Microsoft.App/environments` に委任した専用の `PiiMaskingSubnet`（設計サイズ `/26`）に置く。既存のサブネット、委任、接続先との重複を配備前に確認する。アプリと環境は `svc`、NSG・経路とサブネットは `nw`、独立したユーザー割り当て ID は `id` に配置する。業務入口を APIM に限定し、専用の実行 ID で許可済みの推論先・Language・Cosmos DB に閉域接続する。

[段階的な配備と停止](../../operations/deployment.md#pii-専用中継と-responses-websocket-を切り替える)では、全環境で初回の基盤配備時に PII 専用の内部環境を作成する。Responses WebSocket を使う場合は監査中継の転送も準備する。[第15章](../../setup/15-deploy-gateway.md#pii-relay)で専用鍵、PII 専用 ACA、APIM の REST 接続を順に用意し、Gateway を 1 回配備する。既存の対象操作が未移行の場合は通常更新を止め、専用中継への移行を別途計画する。

REST の動作を確認後、WebSocket API は接続先を閉じた状態で認証と Product 所属を照合し、最後に APIM で開通する。実経路での受入後、Broker と Portal 本体の稼働を確認してカタログを同期する。権限を縮小する場合は WebSocket の受付を先に停止し、既存接続の終了を確認してから Product の関連付けを見直す。

| 検証対象 | 合格条件 |
| --- | --- |
| 処理の統一 | 同じ合成入力・主体・適用条件で REST と WS の検査結果が一致する。マスキングを省略しても対象操作が同じ専用中継を通る。音声経路に本文が残らない |
| 接続と検査の並列性 | 固定 4 接続・固定 4 検査の受付制限を設けない。余力がある状態で 5 件以上を並行処理し、待機接続が検査枠を占めず、検査記録の一致で Language 呼び出しが省ける |
| 過負荷と障害 | CPU・メモリ・処理中のデータ量・待ち時間を測ってスケールさせる。Language の 429 では `Retry-After` を尊重し、期限内に限り再試行する。検査不能時の送信停止と監査欠落時の通知を個別に確認する |
| 長時間通信 | 接続上限、途中切断、旧 ID、コンテキスト圧縮、再送集中を実経路で検証する。欠番、ツールの重複、未検査入力の流出、応答遅延を照合する |
| 容量 | 監査と PII を有効にして、同時接続数・推論頻度・未検査断片数・Language の実効枠・Event Hubs の転送量を測る。レプリカ数・スケール条件・必要な増枠は測定後に決定する |

[Microsoft の再接続仕様](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/websockets#reconnect-and-recover) · [推論中の追加入力](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses-multi-agent) · [APIM の WebSocket](https://learn.microsoft.com/en-us/azure/api-management/websocket-api) · [Azure Language の制限](https://learn.microsoft.com/en-us/azure/ai-services/language-service/concepts/data-limits) · [ACA のサブネット要件](https://learn.microsoft.com/en-us/azure/container-apps/custom-virtual-networks#subnet)
