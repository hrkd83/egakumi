# Gatewayの本文監査と第三者検査の設計

**基盤資材の実装。** 中継、Event Hubs Capture、WORM保管、索引、監視を標準構築に組み込む。Azureでの受入と本番容量の確定は別工程で行う。 [現行の監査ログ](audit-log-design.md) · [性能と長時間接続の検証条件](../../testing/gateway-capacity.md)

## 通信経路

```text
利用者 → App Gateway/WAF → Firewall Premium → 専用ACA/YARP → 内部APIM → 接続先
                                                 │
                                                 └→ Event Hubs → 監査Blob（WORM）
                                                        └→ 検査ワーカー → 第三者製品
```

- App Gatewayは公開HTTPS 443でTLSを終端してWAFを適用する。業務APIの既定経路とパス別WAF経路を、Firewall経由で監査用ACAの内部VIPへ向ける。バックエンドはACA標準HTTP ingressのHTTPS 443を使い、FQDN・SNI・証明書・正常性プローブを確認する。App GatewayからACAへの区間をFirewall PremiumのApplication Ruleで復号・再暗号化し、IDPSは `Deny`（Alert and Deny）を維持する。 [現行のFirewallポリシー](../architecture/firewall-policy-design.md) · [App GatewayとFirewallのTLS検査](https://learn.microsoft.com/en-us/azure/architecture/example-scenario/gateway/application-gateway-before-azure-firewall) · [ACA ingress](https://learn.microsoft.com/en-us/azure/container-apps/ingress-overview)
- 専用の内部ACA環境・委任サブネットを用意する。App GatewayからACAの内部VIPへのUDRはFirewallを指す。FirewallのApplication Ruleが送信元をSNATするため、ACAはFirewallへVNet内の経路で応答する。ACAはFirewallサブネットからの業務受信を許可し、基盤に必要な通信を別規則で許可する。ACAからAPIM内部VIPへの接続はVNet内の直接HTTPS 443とし、YARPがAPIMのFQDNと証明書を検証する。この区間でFirewallを再通過させない。 [Azureの実効ルート](https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-udr-overview#how-azure-selects-routes-for-traffic-routing)
- ACAの入口でTLSを終端し、環境内のingressと中継コンテナーの間もACAの環境内暗号化を有効にする。YARPでは平文になったHTTPの本文を扱い、APIM向けには別のTLS接続を使う。負荷試験ではこの暗号化を含める。 [ACA環境内の暗号化](https://learn.microsoft.com/en-us/azure/container-apps/ingress-environment-configuration#peer-to-peer-encryption-in-the-azure-container-apps-environment)
- APIMの業務用HTTPS受信元は監査中継専用の `AuditRelaySubnet` に絞る。索引Jobの内部ACA環境は `AuditIndexSubnet` に分け、索引Jobからは監査BlobとACRのPrivate Endpointおよび必要なACA基盤通信を許可する。App GatewayからAPIMへの旧業務経路・許可と、管理VMからAPIMへの業務API直通を閉じる。管理VMから業務APIを確認するときもApp Gateway経由を使う。APIMのAzure管理通信・正常性プローブ・内部同期は製品要件に従って許可する。Portalの公開経路とAPIMからFoundry・Broker等への接続はそれぞれ現行の用途を維持する。 [現行の通信要件](../architecture/network-communication-requirements.md) · [APIMのVNet要件](https://learn.microsoft.com/en-us/azure/api-management/virtual-network-reference)
- App Gatewayが上書きする入口証明を、信頼した入口から受けた要求でYARPがAPIMへ引き継ぐ。APIMで従来どおり照合し、入口証明は監査コピーから除く。業務認証・認可、レート制限、上流選択、Graph OBOとCredential Managerは、現行のAPIMとCredential Brokerで処理する。YARPは固定のAPIM宛先へ転送する。 [現行の監査識別情報](audit-identification.md)

## 本文の取得範囲

| 経路・内容 | 取得する証跡 |
| --- | --- |
| 通常HTTP | YARPが取得した要求本文と、APIMが返してYARPが送出した応答本文。APIMで認証・認可を拒否した要求とその応答、下流が返したエラーも内部保管の対象とする。 |
| SSE | HTTPの要求本文と、応答のイベントまたは連番付きの本文断片。イベント順、APIM応答の開始、終端イベント、切断を区別する。途中のHTTP 200だけで完了と判定しない。 |
| 音声・画像・添付 | 取得できる文字起こしや関連する業務テキストを扱う。バイナリ実体は保管・送信の対象外とし、形式・観測バイト数に加え、画像・音声・PDF等を完全に観測できた場合はSHA-256を照合に使う。 |
| [Responses WebSocket](../architecture/responses-websocket-and-pii.md)（有効時） | 101 成功後のテキストを方向別に復元し、資格情報を除去して保存する。接続 ID と推論ごとの監査 ID、連番、終端で照合する。PII 検査前の入力を扱う。 |
| 音声など他の WebSocket | ハンドシェイクと接続は同じ業務経路で透過中継する。基盤は接続・終了・失敗を記録し、接続後の業務テキストや音声の監査は呼び出し側で行う。 |
| WebRTC | 基盤が通過を観測できるセッション制御を記録する。メディアや通話内容の監査は呼び出し側で行う。 |

YARPは本線の業務本文、SSEイベント、HTTPステータスを変えずに逐次転送し、同じ入出力から監査用のコピーを取る。大きなテキストは取得できた本文全体を分割・圧縮し、連番で順序と欠番を確認できるようにする。早期拒否や切断で一部だけ取得できた場合は、取得範囲と理由を記録する。監査コピーのバッファは本線から分離し、途中のSSE全体を中継のメモリに保持しない。中継からの送出を記録し、利用側の受領には利用側の証跡を使う。WAF・Firewallで先に遮断された要求は該当機器の診断で確認する。 [YARPのストリーミング処理](https://learn.microsoft.com/en-us/aspnet/core/fundamentals/servers/yarp/middleware?view=aspnetcore-10.0) · [APIMのSSE](https://learn.microsoft.com/en-us/azure/api-management/how-to-server-sent-events)

コピーでは認証ヘッダー、購読キー、Cookie、入口証明、署名付きURL等の資格情報を保存・外部送信の前に除去する。本文では認証用途が明確な項目の値と、既知の形式に一致する資格情報を除去する。業務用の `token`・`signature`・`secret` は項目名だけで除外しない。取得範囲と終了理由は終端レコードに記録する。圧縮付きのHTTP本文、バイナリ、フォーム等の対象外形式は本線を通し、本文の代わりに除外理由を記録する。自由記述に含まれる秘密の全件検出は保証できない。Credential Managerの接続操作は監査IDと終端情報を記録し、本文を除外する。業務APIが返す接続案内からも、セッショントークン、ポーリング用の秘密、ログインURLを除去する。

## 保存、検索、第三者検査

1. YARPで監査用要求IDを発行する。App Gatewayの相関IDとAPIM要求IDを照合できる形で保持する。各本文断片に要求ID・方向・連番を付け、転送・取得・配送の状態を区別する。欠番、終端記録のない要求、既存診断にしか存在しない要求を照合対象にする。 [現行の相関方法](audit-identification.md)
2. 中継の有界メモリキューから、資格情報を除いたコピーをバックグラウンドでEvent Hubsへ送る。`prod` はPremiumで90日、`stg` はPremiumで7日、`dev` はStandardで7日を再処理用の保持期間とする。業務転送は検査結果やEvent Hubsの受領を待たず、追加の永続退避先は設けない。保持済みイベントの再処理時は要求ID・方向・連番で重複を識別する。圧縮後のサイズ、イベント数、保持費用を測って容量を決める。 [Event Hubsの容量](../configuration/capacity/event-hubs.md) · [階層別の制限](https://learn.microsoft.com/en-us/azure/event-hubs/compare-tiers)
3. 本文と検査結果はEvent Hubs Captureで、プラットフォーム監査Storage（`plat`）の `gateway-audit-payload` に保存する。本文と各監査Storageの標準診断ログには、`prod` で `Locked` 2,557日、`stg` と `dev` で `Unlocked` 21日の保持ポリシーを設定する。本文BlobはHotで着信し、全プロファイルで作成後1日を超えるとColdの移行対象になる。Archiveは `prod` が最終更新後1,095日超かつ最終層変更後30日超、`stg` と `dev` が最終更新後16日超かつ最終層変更後2日超。層移行の対象はCaptureのBlock Blob。通常運用で本文を削除する前に、担当者が対象Blobの保持期間と保管終了を確認する。CaptureのマネージドIDによる書き込みと、障害後の補完の成立は、現行のStorageネットワーク制御と対象プロファイルの保持設定のもとで確認する。 [保持・層移行設定](../../../infra/config/capacity/storage.json) · [Captureと障害後の補完](https://learn.microsoft.com/en-us/azure/event-hubs/event-hubs-capture-overview#capture-windowing) · [WORMとアクセス層](https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-storage-overview#access-tiers) · [ライフサイクルの条件](https://learn.microsoft.com/en-us/azure/storage/blobs/lifecycle-management-policy-structure#action-run-conditions)
4. 日時・監査ID・保存先だけの索引をオンラインで保持する。索引は着信を確認したBlobを参照し、作成から `prod` は2,557日、`stg` と `dev` は21日を超えたものがライフサイクルの削除対象になる。調査時は索引から必要なBlobを特定し、Archiveにある場合はオンラインの調査先へコピーして本文を照合する。Log Analyticsは監視、直近90日の照合、欠落・遅延の可視化に使う。既存のApp Gateway、Firewall、APIM、Foundryの標準診断と、Application Insights経由のFoundryトレースも利用する。 [現行の監査ログ設計](audit-log-design.md) · [Archiveの復元](https://learn.microsoft.com/en-us/azure/storage/blobs/archive-rehydrate-overview)
5. 検査ワーカーはAPIMの認証・操作認可を照合し、送信を許可したAPIの監査コピーだけを製品別アダプターへ渡す。入力は認可確認後に業務処理と並行して送り、通常HTTPの出力は応答が揃い次第、SSEの出力は配信完了後にまとめて送る。判定、規則の版、製品側の検査ID、未実施・失敗理由を監査IDで関連付け、検査結果も独立した監査イベントとして保管する。今回は合成データで動かす検査モックとイベント形式を用意する。検査製品へ渡す項目と追加のマスキング、実送信、検査結果の取り込み、専用ワーカーの配備は製品決定時の範囲とする。IBM watsonx.governanceなどの候補から実製品を選ぶ際に、形式・上限、送信項目、処理先、保持と再試行条件を確認する。
6. Event Hubsの受領、Blobへの着信、検査完了を別々に記録する。受領前のキュー飽和や中継停止による本文欠落は、App Gateway・APIMの診断ログとの照合や連番でも検知し、確認した時点で通知する。Event Hubsに残っていて再処理可能な保存遅延は、しきい値を超えた時点で警告する。Captureの滞留が続く時間と索引Jobの未実行・遅延の初期しきい値は30分とし、受入で取り込み・復旧時間を測って見直す。中継の送信失敗は個別に通知し、診断とEvent Hubs応答終端の受領記録との差分も通知する。受領済みの断片の連番は、索引から取得した対象Blobを監査ID単位で照合する。

## Responses 要求の保存と復元

サービス提供前の形式比較は合成データで単発実行する。保存処理は Event Hubs Capture に着信した後で動作する。受入中は全量の Avro を正本とし、既存の索引、保持設定、取得経路を使い続ける。HTTP の転送や SSE の送信は、既存項目の検索、Event Hubs の受領、Blob 保存、索引の完了を待たない。中継のキューや送信で失ったデータは、着信後の再処理では回復できない。中継の損失、受領、Capture 着信、履歴保存の結果を分けて照合する。

この履歴変換は HTTP の Responses 作成要求に限る。WebSocket のイベントは推論ごとの監査記録として別に扱う。中継は Responses 作成操作と Codex 系クライアントを示す値を要求終端に限って記録する。クライアントの申告は形式を選ぶ手掛かりに限る。閲覧権限の判定や共有範囲の拡大には使わない。完全な JSON 要求だけを対象に、資格情報を除去した監査コピーを復元する。これは推論前の PII マスキングより前の本文なので、原本と同じ機密性で扱う。

1. 保管先、Capture の名前空間とハブ、保持期間、Capture の作成日（UTC）ごとに監査専用の鍵から HMAC 用の鍵を導出する。閲覧権限が異なる単位は保管先と鍵を分ける。同一の権限境界を維持できない場合は実データを変換しない。
2. `input` 配列の各項目は、種類・role・ツール ID・空白を含む UTF-8 の原文を HMAC-SHA-256 で照合する。一致する項目は同じ日付の範囲だけで共有する。項目の順序と反復、区切り、`instructions`、`tools` などは要求ごとに保存する。再試行には別の監査 ID が付く。
3. 各実体を作成専用で書き、既存の場合も内容と作成日時を読み戻す。Capture の作成日が UTC で終わった時点から、さらに 21 日間保護できることを確認してから、監査 ID ごとの参照一覧を確定する。日付をまたぐ場合は別の実体を使う。HMAC と参照を検証し、元のバイト列に戻せた要求だけを新形式の確認済みとして記録する。
4. SSE、途中切断、対象外、変換上限を超えた要求は、連番・終端を含む全量の WORM で保持する。先行する Capture の遅延には再走査を使う。原本の保持、変換先の保護、書き込み・読戻しが未確認なら未確定として記録し、再実行で照合する。

[サービス提供前の単発比較](../../../apps/gateway-audit/processor/README.md#サービス提供前の単発比較)を参照する。切替の判断には、同一要求の復元、保存量と読戻し回数、保持期限をまたぐ保護、Archive からの復元、障害時の通知を実環境で確認する。

## テナントと権限

利用者のBearer認証、Graph OBO、Event Hubs・監査Blob・監視先には共通の `tenantId` を使う。中継、検査ワーカー、保管連携には用途別のマネージドIDと必要なRBACだけを割り当てる。本文は監査担当の保護された読み取り権限で扱い、通常監視の権限から分ける。 [テナントの設定](../../setup/04-params.md) · [Event HubsとマネージドID](https://learn.microsoft.com/en-us/azure/event-hubs/event-hubs-capture-managed-identity)

本文監査を有効にした環境では、Graphの `/me` 応答に含まれる利用者ID、UPN、メール、従業員IDなども本文の保存対象になる。資格情報向けのマスキングはこれらのプロフィール項目には適用されない。受入時に、プロフィールの保管範囲と本文を閲覧できる担当者を確認する。 [Graph APIの応答項目](../../../apps/api-gateway/apis/graph-profile-v1.json)

## 調査と復元

監査担当者本人に、プラットフォーム監査Storageの `gateway-audit-index` と `gateway-audit-payload` に限って、必要な期間だけBlob読み取り権限を付与する。日時の分かる事案は索引のUTC日付・時間プレフィックスから、監査IDとAvro Blobのパスを特定する。BlobがArchiveの場合は原本の層と保護を維持し、層移行ルールの範囲外にあるアクセス制御済みのオンライン調査先へコピーする。64 MiBを超えるCapture Blobは、Private Endpointへ到達できる管理端末からAzure CLIまたはStorage Explorerを使って読む。 [管理VMからの監査データ取得](../../operations/management-client.md) · [Archiveからの復元](https://learn.microsoft.com/en-us/azure/storage/blobs/archive-rehydrate-overview)

本文と索引の書き込みは別IDが行う。索引Jobの再走査はEvent Hubsの保持期間に7日を加え、`prod` は97日、`stg` と `dev` は14日を対象とする。Captureが期限ぎりぎりに補完したオブジェクトを処理するため、追加の7日以内に再走査が一巡するかを受入で確認する。短期のArchive移行は14日の再走査範囲より後に設定している。長期停止で通常走査が大きく遅れた場合も、Archive移行の受入前に未処理の索引を確認する。 [索引Jobと検査イベント](../../../apps/gateway-audit/processor/README.md)

## 受入条件

- App GatewayのWAF、FirewallのTLS検査・遮断、専用ACAからAPIMへの直接TLS、公開・管理VM・別ACAからの業務直通拒否、製品管理通信の成立を確認する。入口証明ヘッダーの欠落・誤値・重複を合成データで試し、拒否されることを確認する。
- 通常HTTPとSSEの入出力を中継前後で照合する。ヘッダー送出前の待ち、イベント間の無通信、長時間の連続配信、途中切断、WebSocket upgradeを個別に確認する。ACA標準HTTP ingressの240秒の記載を踏まえ、App Gateway・Firewall・APIM・YARPを含む実経路で採用可否を判断する。クライアントやバックエンドが `Content-Encoding: gzip` や `br` を使う場合は本文の欠落が通知されるため、提供予定のAPIで送受信時の形式も確認する。 [Gatewayの容量・性能試験](../../testing/gateway-capacity.md) · [中継の採取対象](../../../apps/gateway-audit/relay/README.md)
- Event Hubsの停止・復旧、有界キューの飽和、切り替え時の中継停止で、業務転送と監査の状態が区別されることを確認する。保持済みイベントの再処理、欠番検知、検索・保管・閲覧権限を合成データで確認する。本番の保護試験では `Locked` による上書き・削除の拒否を確認する。
- オンライン索引からの特定、Cold・Archiveへの移行、移行後の保持ポリシー、Archiveからの復元を確認する。 `stg` と `dev` の短期受入は初回構築手順を使う。Captureが現行のネットワーク制御で成立しない場合は、Private Endpoint経由で書き込む方式を比較してから保管方式を再判断する。 [短期ライフサイクルの受入](../../setup/18-verify-deployment.md#本文監査の短期ライフサイクル)
- 共通の `tenantId` で、認証・Graph OBO・Credential Managerと監査用マネージドIDがそれぞれ動作することを確認する。監査BlobとLog Analyticsに合成の資格情報が残らないことを確認する。
- 第三者製品の接続後に、送信対象と追加のマスキング、製品の要求に資格情報が含まれないこと、停止・復旧時の業務応答と検査遅延、監査IDと検査結果の照合を確認する。

標準ingressで長時間SSEが完走しない場合は、切断地点を確認する。ACA ingressの無通信時間が原因なら、Premium ingressの変更可能範囲（4〜30分）で再試験する。標準HTTPSのACA経路で要件を満たせない場合は、内部Standard Load Balancerの443配下にYARPのVM Scale Setを置く構成を比較する。ACAの外部TCP ingressでは443を指定できないため、このHTTPS経路のままTCP ingressへ差し替えることはできない。 [ACA Premium ingress](https://learn.microsoft.com/en-us/azure/container-apps/ingress-environment-configuration) · [ACAのポート要件](https://learn.microsoft.com/en-us/azure/container-apps/ingress-how-to#ingress-settings) · [Azure Load Balancer](https://learn.microsoft.com/en-us/azure/load-balancer/load-balancer-overview)

## ローカルで確認した範囲

単一のYARPを2 vCPU・1.5 GiBに制限し、通常HTTPは要求・応答とも4 KiB、SSEは512 Bの合成イベントを200 msごとに送り、監査コピーの受け手はメモリ上で代用した。250秒の試験では通常HTTP 750 RPSと同時SSE 1,000本を処理し、HTTP 187,500件とSSEイベント125万件が完了した。短時間の試験ではYARPから合成バックエンドまでHTTPSで接続し、通常HTTP 1,000 RPSと同時SSE 2,000本を処理した。Azureの通し試験ではACAの標準HTTPS、App Gateway、Firewall、APIM、Event Hubs、WORMまで含めて、[性能目標](../../testing/gateway-capacity.md)の負荷と本文サイズで確認する。

## 監査コピーを含むローカル試作

1レプリカ（2 vCPU・4 GiB）で、透過中継と監査コピー付き中継を比較する。試験用のYARPから合成バックエンドへ、証明書検証を伴うHTTPSで接続する。 [再現手順と試験資材](../../../tests/audit/yarp/README.md) · [性能の合格条件](../../testing/gateway-capacity.md#azureでの受入目標)

合成データで通常HTTPの入出力、401・403、送信途中の拒否、SSEの途中切断、バイナリの除外、分割・圧縮した本文の復元を確認した。資格情報の除去試験は合成マーカーと平文の `Bearer ` 値を対象にした。模擬送信先を停止してキューを上限に達させても、通常HTTPとSSEは完了し、監査側の欠落を計数した。再開後はキューが空になり、新規の監査コピーも届いた。別試験では、最初の応答まで120秒の待機と、イベント間の60秒の無通信をそれぞれ含むSSEが完走した。

同じDocker環境で、監査あり・なしの各1レプリカを並行して測定した。両方とも同時SSE 500本を15分3秒維持し、通常HTTPは各20 RPSで18,000件が完了した。SSEは毎秒約1イベント、1イベント256バイトの合成負荷とし、両経路でHTTP・SSEの失敗は0件だった。

| ローカル測定値 | 監査なし | 監査あり |
| --- | ---: | ---: |
| 通常HTTPの応答完了 p95 | 2.86 ms | 3.04 ms |
| 最初のSSEイベント p95 | 9.17 ms | 9.50 ms |
| YARPプロセスのピークメモリ | 193.6 MiB | 196.3 MiB |

監査ありでは通信の入出力約753 MBに対して、模擬受信側のgzip出力は約336 MBだった。送信側と受信側の37,000件の入出力終端と全本文バイト数が一致し、正常時の欠番・破棄は0件だった。圧縮量は合成データでの値であり、業務本文の分布とイベントの付帯情報を含めて見積もり直す。ACAのマネージドingress、実Event Hubsへの送信、CaptureからWORMへの保管、第三者製品は実経路で受け入れ確認する。
