# 日本語の監視通知を準備・検証する

**日本語の定期配信を確認するまでは Azure Monitor の標準メールを維持します。** [第08章](../setup/08-notification-delivery.md)で試験メールを1通受信し、試験専用の資源を回収します。アプリの受入確認後は `live` で定期配信を開始し、動作を確認してから標準通知を切り替えます。実際の送受信と切替結果は導入先ごとに検証してください。以下の件名、文面、時刻、件数は架空の例です。

## 日本語メールの設計

5分ごとに専用の Container Apps Job が実測値を評価します。即時の条件は最初の評価で扱います。ログ到着までの遅延と配信所要時間が加わります。配信開始後の定例メールは毎朝9時30分（日本時間）以降の最初の実行で1通です。

> **【証明書日報・更新中】【本番】5月1日の有効期限と更新状況**
>
> 公開TLS　残り45日（2026/06/15 09:30まで）　配信を確認済み
>
> Firewall中間CA　残り729日（2028/04/29 09:30まで）　使用中・自動更新対象
>
> FirewallルートCA　残り1825日（2031/04/30 09:30まで）　自動更新有効
>
> 更新状況　切り替え済み・旧ルートを併用して経過確認中
>
> 自動更新の対象です。問題が続く場合は更新処理を調査してください。

> **【警告】【本番】FirewallルートCA 残り850日**
>
> FirewallルートCA　残り850日（2028/08/28 09:30まで）　自動更新有効。有効期間730日の中間CAをこのルートで発行できるのは、あと約120日です。現在は新旧ルートの信頼を設定中です。
>
> 自動更新の対象です。問題が続く場合は更新処理を調査してください。
>
> 確認時刻　2026年05月01日 09時30分（日本時間）

期限を読めない場合は確認不能、更新処理中は更新中、切り戻しは要確認です。ルート自動更新の無効を確認した場合に限り計画移行を案内します。有効化状況を取得できなければ日次処理と設定の確認を案内します。開発・検証の中間CA短期試験の間隔を証明書の残日数には使いません。

## 判断基準

| 監視対象 | 通知する条件 | 復旧・再通知 |
| --- | --- | --- |
| 権限・監査保護・ネットワーク・診断・エクスポート | 重要な権限変更、削除、公開範囲拡大、保持短縮、停止、転送先変更、収集対象縮小 | 変更イベントごとに1回。変更前の状態や操作の詳細が AzureActivity にない場合は差分を断定できない |
| Azure の正常性 | 対象リソースの利用不能、10分続く性能低下、関係するサービス障害、影響のある保守、対応依頼 | 利用可能・解消を確認。保守予定は1回 |
| Gateway・Firewall | 接続先の正常台数が0、Firewall正常性0%、部分異常が5分継続 | 全接続先正常・正常性100%が5分継続 |
| APIM | Premiumの容量が15分平均80%超、15分の5xxが100件以上の要求では5%超、少量時は3件以上かつ50%以上。要求実績があるのに標準ログが30分未着 | 容量70%未満、正常応答ありかつ5xxが1%以下、新しいログの到着 |
| 監査中継・索引 | 受領が10分後に未確認でさらに5分後も未着、記録欠損、索引の進捗なし30分または遅れ30分超、データ異常・連続失敗 | 未着分の受領、転送再開、索引の遅れ5分以内を2回。未着が千件を超えた場合は別途全件照合が必要 |
| Capture・Blob・転送 | 15分保存停止、90分滞留、認証失敗、未解消の競合、転送未再開、Blobの15分平均可用性99%未満 | 保存再開、滞留解消、可用性99.9%以上。処理再開後も過去の欠損は別途照合 |
| Application Insights | 取得した日次上限の80%、100%に到達 | リセット時刻を反映し各段階で1回 |
| 公開TLS | 残14日で警告、7日で重大、失効で緊急。自動更新失敗、9時・21時の結果が75分未着、配信不一致 | Gateway・Portalの実際の証明書を定期実行の公開証明書と照合 |
| 中間CA | 使用中の残60日・30日・失効、更新失敗、発行45分または適用90分の停滞 | 切り替えと通信成功。開発・検証の短期更新失敗と実期限接近を区別 |
| ルートCA | 残910日で更新開始。未完了で残850日に達したら警告、790日で重大、失効で緊急。発行時に730日と1秒を確保できなければ、そのルートでの中間CAの新規発行を停止 | 新旧併用を24時間以上維持。翌日以降の確認、API・Portal両方の通信、新しい信頼だけでの再確認を経て完了 |

継続障害は初回・重大度上昇時と、1時間後、その後24時間ごとに通知します。復旧の通知は同じ障害につき1回です。欠測による自動解除はしません。対象名と原因、取るべき行動、確認時刻に絞り、要求本文、個人名、識別子、Azureの生ログはメールに含めません。

ルートCAの標準有効期間は5年です。新規発行する中間CAの満了は発行時刻の730日後で、ルートより1秒以上早いことを要求します。日報には期限までの実残日数と、残り910日以下なら730日間の新規発行が可能な期間の目安を載せます。日数表示は切り捨てのため、発行可否は秒単位の期限で判断します。稼働中の中間CAの残り日数は日々減り、通常は残り90日で更新します。[Azure Firewall の適用要件である1年](https://learn.microsoft.com/azure/firewall/premium-certificates#intermediate-ca-certificate-requirements)と、発行時に確保する期間は別々に検査します。

試行ジョブの日次取り込み量は通常の計測9表からの推計です。生成 AI 本文の `AppGenAIContent` は閲覧権限と集計の対象外で、実際の課金対象量との差が生じることがあります。APIM ログの標準アラートが自動解消した場合は、新しい取り込みを確認してから復旧と判断します。

## 二重送信の防止

| 事象 | 標準通知の切替後に使う経路 |
| --- | --- |
| 権限付与・ネットワーク・監査保護・転送設定の変更成功 | 監視ジョブが対象と変更内容を判定し、重要な差分だけ日本語で通知。通常の再配備は監査ログに残す |
| 管理操作の失敗、診断設定の削除 | 標準メール。診断設定の削除はログ転送自体が止まる恐れがあるため、成功時もこの経路だけを使う |
| Gateway・Firewall・APIM の稼働、監査保存、証明書、関連する Azure 障害 | 日本語の異常・復旧通知と証明書日報。対応する標準ルールのメール送信を外す |
| 通知ジョブ・送信ジョブの死活、Firewall CA の実行基盤エラー、24時間の取り込み総量 | 標準メール。取り込み総量は日本語通知の日次上限比率と集計対象・期間が異なる |

監視ジョブは同じ障害の状態と配信済みの日報の日付を保存します。送信キューには登録済みの処理IDを残し、登録後に応答が途切れても同じ一括登録を繰り返しません。送信ジョブはBlobのリースを取得し、ACSへの送信前に処理IDと送信意図を記録します。結果不明時は同じIDの状態だけを照会します。ACSが受理していない可能性も残るため、未着なら送信結果を調査します。受信箱への配達回数を保証する仕組みではありません。

## 通信と認証の範囲

| 経路 | 接続と権限 |
| --- | --- |
| 実行・イメージ取得 | 監視と試験登録は証明書用の内部環境、送信は専用サブネットの内部環境で実行します。外部からの起動URLはありません。イメージ取得専用のマネージドIDで、Private Endpoint 経由の ACR から `notification-worker` だけを読み取ります。 |
| 判定と状態 | 監視IDは対象のログ・メトリック・取り込み上限を読み取ります。`job` は状態を読むだけです。`live` では専用 Blob で監視状態を更新し、送信待ちの通知を登録します。 |
| 送信待ちの受け渡し | Private Endpoint 経由の Blob を使います。試験専用IDは `notification-probe/queue.json`、本監視IDは `notification-outbox/queue.json` に登録します。送信ジョブは段階に対応するキューを読み書きします。Blob のリースで同時更新を防ぎます。 |
| 管理APIと公開TLS | 監視照会は Azure 管理 API への既存の許可経路を使います。公開証明書の照合は Gateway と Portal の2ホストに限り、Firewall 経由の HTTPS で行います。メール本文やトークンを渡しません。 |
| メール | 送信ジョブだけが専用 ACS の公開 API に接続します。監視・試験登録IDには ACS の送信権限を付けず、送信IDには監視ログの参照権限を付けません。 |
| 死活監視 | 定期ジョブの失敗と直近15分の正常記録の欠落を5分ごとに検査し、専用アクショングループから標準メールで通知します。手動試験の実行履歴と受信は都度確認します。 |

### ACS Email の送信経路と権限

**送信と送信結果の照会には公開 API への例外が必要です。** [ACS のセキュリティ基準](https://learn.microsoft.com/security/benchmark/azure/baselines/azure-communication-services-security-baseline)と [Private Link 対応サービス](https://learn.microsoft.com/azure/private-link/availability)では、ACS Email 送信 API の Private Endpoint 対応を確認できません。送信元ドメインの認証と通信経路の制限は別々に確認します。

- **通信の制限**　送信環境の `NotificationSenderSubnet` から、メール用の通信先として専用 ACS のホスト名1件への HTTPS 443 を Firewall で許可します。送信ジョブは配備時に確認したホストを使用し、別ホストへの転送を拒否します。
- **内容と宛先**　監視ジョブは種類、重大度、時刻、残日数、件数などの決められた項目を渡します。[送信処理](../../apps/notification-worker/mailer.py)で内容を検証し、固定の日本語テンプレートと配備時に指定した宛先を使います。要求本文、ログ原文、任意のURLや宛先をキューに渡しません。
- **認証と権限**　専用 ACS のローカル認証を無効にし、[マネージド ID で認証](https://learn.microsoft.com/azure/communication-services/concepts/authentication)します。[公開されている操作一覧](https://learn.microsoft.com/azure/role-based-access-control/permissions/integration#microsoftcommunication)では送信専用の権限を確認できていません。[送信資材](../../infra/modules/monitoring/notification-sender.bicep)で専用ACS 1件に限り、送信IDに読み書きを付与します。書き込みは設定変更も許すので、専用IDと専用ACSを他用途と共有しません。送信に必要な権限の充足は受信試験で確認します。

## 段階的な導入

初回の `monitoring.notificationSettings.phase` は `prepare` です。既存のparamsに `monitoring.notificationSettings` がなければ、再配備しても通知用の追加資源は作成されません。移行時は[第04章](../setup/04-params.md#notification-existing-network)で通知設定と `network.subnetPrefixes.mail` の `/27` を併せて指定します。

1. [構築入力](../../params/params.schema.json)の `monitoring.operatorEmailAddresses` に受信合意済みの宛先を設定します。対象の所有・利用料金・送信枠・IAMを確認し、変更承認を得ます。
2. 送信ドメインを導入先の値に置き換え、共通の保管地域を確認します。通知用の両サービス名は[Bicepが生成](../reference/configuration/parameters.md#通知用のサービス名)します。`prepare` で専用の Email Communication Services と送信ドメインを作成します。Gateway と Portal の共通の親にある `alerts.example.com` のような専用サブドメインを使い、既存の Web、メール、ACME 検証用の設定を維持します。
3. [ACS の手順](https://learn.microsoft.com/azure/communication-services/quickstarts/email/add-custom-verified-domains)に従い、承認された DNS 変更として所有権の TXT、SPF、DKIM の2レコードを登録・検証します。`link` は全検証の完了を条件に専用 ACS にリンクします。既定の送信名は DoNotReply です。名前が既存の共用 ACS と衝突した場合は上書きせず、配備を停止します。
4. [第08章のイメージ取り込み](../setup/08-notification-delivery.md#notification-image)で審査済みの版を非公開レジストリの `notification-worker` へ取り込みます。公開 TLS Job と Firewall CA Job も日次記録に対応する版を使います。[ルートCAの自動更新](../reference/architecture/firewall-ca-lifecycle.md)は既定で無効です。専用の権限とイメージの確認が必要です。
5. 初回は `link` から `probe`、`standby` の順に進み、アプリの受入確認後に `live` を配備します。送信を伴わない読取試行 `job` は初回手順に含めません。試行中の場合は実行履歴を確認し、試行の停止と撤去を終えてから `probe` を開始します。入力の段階だけを変更しても、増分配備では以前のジョブが残ります。

<a id="notification-resources"></a>

## 通常運用に残す資源と試験後に削除する資源

### 通常運用に残す資源

[第05章](../setup/05-build-infra.md)は共用基盤を用意します。8-3から8-5でジョブを配備するときは、[通知専用コマンド](../../scripts/deployment/deploy_notification.py)から監視用リソースグループの[通知モジュール](../../infra/modules/monitoring/notification-runtime.bicep)を増分配備します。同じ名前の資源は更新されるため、再実行前にも対象の環境と変更計画を確認します。

| 初回の作成・変更 | 資源と用途 | 構築資材 |
| --- | --- | --- |
| 第05章 | `NotificationSenderSubnet`、NSG、ルート、実行環境の通信経路、ACRとBlobへの閉域接続。監視・試験登録は既存の証明書用実行環境を共有 | [ネットワーク](../../infra/modules/network/network.bicep)・[送信経路](../../infra/modules/network/notification-network.bicep)・[証明書用経路](../../infra/modules/certificates/certificate-network.bicep) |
| 第05章 `prepare` → 第07章 → 8-1 `link` | Email Communication Services と専用ドメインを作成し、公開DNSで検証後、専用ACSにリンク。公開DNSのレコードは別管理 | [登録](../../infra/modules/monitoring/notification-email.bicep)・[DNS検証](../setup/07-notification-dns.md)・[リンク](../../infra/modules/monitoring/notification-email-link.bicep) |
| 8-2 | 非公開ACRの `notification-worker` イメージ。取り込み時だけ許可した例外は取り込み後に解除 | [取り込み処理](../../scripts/operations/import_notification_image.py) |
| 8-3 `probe` | リンク済みACSへのHTTPS許可、送信ID `id-<stem>-notify-send` と専用ACSへの権限、死活監視の通知先 `ag-<stem>-notification-health` | [Firewall規則](../../infra/modules/network/notification-acs.bicep)・[送信ID](../../infra/modules/monitoring/notification-sender.bicep)・[通知先](../../infra/modules/monitoring/notification-delivery.bicep) |
| 8-3 `probe` → 8-4 `standby` | 送信環境 `cae-<stem>-mail`、診断設定、送信ジョブ `job-<stem>-mail`、イメージ取得用 `id-<stem>-mail-pull` と権限、Blob用カスタムロール定義を維持。待機時に通常用コンテナー `notification-outbox` と送信IDの割当を作成 | [送信ジョブ](../../infra/modules/monitoring/notification-sender-job.bicep) |
| 8-5 `live` | 監視ジョブ `job-<stem>-notify`、実行・イメージ取得用ID、監視状態用コンテナー `notifications`、通常用キューへの登録権限、ログとメトリックの参照権限、両ジョブの死活監視。既存の送信ジョブを定期実行に変更 | [監視処理](../../infra/modules/monitoring/notification-runtime.bicep)・[監視ジョブ](../../infra/modules/monitoring/notification-job.bicep)・[ネットワークのメトリック](../../infra/modules/monitoring/notification-network-metrics.bicep)・[送信処理](../../infra/modules/monitoring/notification-sender.bicep) |

### 8-3の `probe` でだけ作成し、8-4で回収する資源

配備計画の `probeResources` は試験資源を作成・更新する段階かどうかを示します。`probe` の適用時に試験用コンテナーを作成し、登録ジョブの手動起動で初めて `queue.json` に試験メッセージを書き込みます。`standby` で `probeResources=false` になっても試験資源は残ります。

次の表は[試験専用の回収コマンド](../../scripts/operations/cleanup_notification_probe.py)が[回収処理](../../scripts/deployment/helpers/cleanup.py)で削除する順序です。全件が存在する初回の件数を示します。

| 順序 | 削除対象 | 作成元 |
| --- | --- | --- |
| 1 | サービス用リソースグループの登録ジョブ `job-<stem>-probe`。証明書用の実行環境は維持 | [登録ジョブ](../../infra/modules/monitoring/notification-sender-job.bicep) |
| 2 | 試験コンテナーに対する登録IDと送信IDのロール割当各1件。通常配信でも使うロール定義と送信IDは維持 | [Blob権限](../../infra/modules/monitoring/notification-sender-job.bicep) |
| 3 | 証明書用ストレージ内の `notification-probe` コンテナー全体。**`queue.json` 以外のデータがあればそれも削除されます** | [コンテナー](../../infra/modules/monitoring/notification-sender-job.bicep)・[試験キューの書き込み](../../apps/notification-worker/delivery.py) |
| 4 | 監視用リソースグループの登録ID `id-<stem>-notify-probe`。管理対象5グループに追加の権限割当があれば回収を停止 | [登録ID](../../infra/modules/monitoring/notification-sender.bicep) |

### 再実行時の判断

- **第05章を再実行する場合**　試験資源は配備対象外です。回収した資源も再作成されません。リンク済みで試験前の旧構成で送信経路または `notificationPlan` が不足する場合は、`link` を維持して[第05章の基盤更新](../setup/05-build-infra.md#notification-foundation)を1回行い、送信経路と `notificationPlan` を準備します。試験の再開や回収には第08章の専用コマンドを使います。
- **`probe` の途中で失敗した場合**　[配備前検査](../../scripts/deployment/helpers/notification_preflight.py)で所有と用途を確認し、同じ段階で計画を確認します。再配備により不足資源が作成されることがあります。既存の試験キューの内容と実行履歴を確認し、送信済みか不明な場合は試験を再登録しません。
- **`standby` へ移行した場合**　送信ジョブは通常用キューに切り替わります。試験資源は残るので、[8-4の回収](../setup/08-notification-delivery.md#notification-standby)を別途実行します。回収中断時は同じ段階で残存資源と権限を確認し、回収コマンドを再実行します。既に削除済みの件数は今回の削除件数に含まれません。
- **回収後**　`standby` の再配備と `live` の配備では試験資源を再作成しません。試験資源が残る場合は `live` への移行を止めます。通常配信のジョブがある状態で `probe` に戻すことはできません。

試験資源の回収に環境全体の[撤去手順](teardown.md)を使わないでください。全体撤去は通常用の送信環境や専用ACS、登録ドメインも対象です。

<a id="notification-probe"></a>

## 試験メールを1通だけ確認する

1. `monitoring.operatorEmailAddresses` の全件について試験送信の合意を確認します。試験メール1通を先頭の宛先に送り、2件目以降は Bcc に設定します。送信元ドメイン、専用の通信経路、ACS の権限について承認を確認できるまでは `link` のままにします。
2. `phase` を `probe` に変更して[8-3](../setup/08-notification-delivery.md#notification-probe)に従って配備します。サービス用リソースグループの `job-<stem>-probe` と `job-<stem>-mail` がともに手動起動で、試験用キューを参照していることを照合します。
3. 実行中や未確認の試験がないことを確認し、Azure ポータルで `job-<stem>-probe` を1回開始します。実行成功と `notification-worker:probe-queued` を確認したら、`job-<stem>-mail` を1回開始します。イメージ、実行引数、環境変数は上書きしません。
4. 対象の実行履歴と `ContainerAppConsoleLogs` で、ACS の受付 `notification-sender:accepted`、送信処理成功 `notification-sender:succeeded` を別々に確認します。受信箱で件名「【配信テスト】【環境表示】日本語の監視通知」、日本語の本文、試験時刻を照合します。`notification-sender:healthy` はジョブの正常終了を示し、空のキューでも記録されます。
5. 失敗や結果不明の場合は新しい試験を登録せず、送信ジョブのログと [送信待ちの記録](../../apps/notification-worker/delivery.py)を確認します。送信前に処理IDと送信意図を保存します。送信結果が不明な場合、次回の送信ジョブは同じIDの状態を照会します。失敗・取消が確定した通知は原因調査の対象です。試験キューへの登録は初回だけに限り、配達後に同じ登録ジョブが起動されても追加しません。

試験送信が成功すると、[送信処理](../../apps/notification-worker/mailer.py)は試験キューの `messages` から処理済みの1件を取り除きます。重複登録を防ぐ `receipt` は残ります。承認済みの読取経路で `notification-probe/queue.json` を確認する場合は、`messages` が空であることを確認します。未処理や結果不明の通知が残っている、または状態が分からない場合は回収しません。

<a id="notification-cutover"></a>

## 定期配信の確認と標準通知の切替

試験メールの受信後は[手動待機と試験資源の回収](../setup/08-notification-delivery.md#notification-standby)を済ませます。[第17章](../setup/17-verify-deployment.md)のアプリ受入確認後に[8-5の定期配信](../setup/08-notification-delivery.md#notification-live)を開始します。初回の `live` 配備と標準通知の切替は別の操作です。両経路が有効な間は、同じ事象の通知が重なることがあります。

1. 監視ジョブ `job-<stem>-notify` が5分ごとに評価し、送信ジョブ `job-<stem>-mail` が1分ずらして5分ごとに実行されることを履歴とログで確認します。[切替前の検査](../../scripts/deployment/helpers/notification_alerts.py)では直近15分について、両ジョブの完了した定期実行と、その実行の正常ログを照合します。失敗記録が残る場合や、実行履歴とログを対応付けられない場合は調査します。
2. 運用メールについて、送信の成功と受信箱への到着を照合します。定期ジョブの成功だけでは未着を検出できません。証明書日報を使う場合は、各証明書の残日数、更新状況と配信時刻を照合します。
3. 死活監視用アクショングループの受信先と標準メールの経路を確認します。異常の発生・継続・復旧、送信失敗時の通知については、それぞれの結果を区別して記録します。未確認の結果を合格扱いにしません。
4. 問題がなければ[8-5の切替計画と適用](../setup/08-notification-delivery.md#notification-switch)へ進みます。対象の[標準ルール](../../infra/modules/monitoring/monitoring-bindings.bicep)、[公開TLS](../../infra/modules/monitoring/certificate-notifications.bicep)、[Firewall CA](../../infra/modules/firewall-ca/monitoring.bicep)の通知先や判定条件を照合し、[両経路の分担](#二重送信の防止)を確認します。

### 標準通知を復元する

切替が途中で止まった場合は対象ごとの反映状況を確認します。変更はルールごとに適用されます。切替を続ける場合も復元する場合も、計画を取り直して残りの変更件数を確認します。日本語の配信を継続できないときは、`live` のまま次のコマンドで復元計画を確認します。

```powershell
python -B scripts/deployment/deploy_notification.py --config "$env:DEPLOY_PARAMS_FILE" --restore-alerts
```

`status=planned`、`action=restore`、対象件数 `targeted` と変更件数 `changes` を確認してから復元を適用します。

```powershell
python -B scripts/deployment/deploy_notification.py --config "$env:DEPLOY_PARAMS_FILE" --restore-alerts --execute
```

適用結果 `status=applied` の `changes` は適用前に数えた件数です。復元計画を取り直し、`changes=0` と標準通知の条件、送信先、実際の受信を確認します。

標準通知を復元しても日本語の定期ジョブは停止しません。配信を止める場合は、監視・送信の両ジョブのスケジュールと未送信分を別途確認します。入力の段階を戻す操作や試験資源の回収では停止できません。

`live` での[第05章の基盤再適用](../setup/05-build-infra.md#notification-foundation)は、すべての対象ルールが日本語通知へ切替済みの場合に限ります。復元中・復元後に基盤を再適用しようとすると、事前検査で停止します。日本語の定期配信を再確認できるまで標準通知を維持します。
