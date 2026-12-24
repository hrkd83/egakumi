# 08. 通知を配備し、日本語メールの受信を確認する

前：[07. 送信ドメインのDNS検証](07-notification-dns.md) · [README](../../README.md#新規クローンから構築する) · 次：[09. egakumi-apiを登録](09-entra-api.md)

初回は8-1から8-4まで進めます。試験メールを1通受信し、試験専用の資源を回収したら、送信ジョブは手動起動のまま待機させます。**8-5は[第17章](17-verify-deployment.md)のアプリ受入確認後に実行します。** 日本語の定期配信を確認するまでは、Azure Monitor の標準メールを維持します。

**リンク済みで試験前の旧構成から再開する場合**は、`phase` を `link` に保ち、[第04章で既存ネットワークを照合](04-params.md#notification-existing-network)します。送信経路や基盤の出力 `notificationPlan` が不足する場合は[第05章の基盤更新](05-build-infra.md#notification-foundation)を1回行います。DNSの4件が検証済みでリンク先が一致すれば、登録・リンクの再実行は不要です。同じイメージの取り込みも済んでいれば、ダイジェスト、宛先と権限を確認して[8-3](#notification-probe)に進みます。

## どの段階で何を作るか

| 手順 | 作成・変更するもの | 試験後の扱い |
| --- | --- | --- |
| [第05章](05-build-infra.md) | 送信ドメインの登録先、送信専用サブネット、NSG、ルート、共通の通信経路 | 維持。第05章を再実行しても試験用の資源は作成されません |
| 8-1・8-2 | 検証済みドメインを専用ACSにリンクし、イメージを非公開ACRへ取り込み | 維持 |
| 8-3 `probe` | 専用ACSへの通信許可、送信環境と手動送信ジョブ、IDと権限、死活監視の通知先 | 通常配信にも使うので維持 |
| 8-3 `probe` | **試験用の登録ジョブ1件、登録用ID 1件、Blobコンテナー1個、そこへの権限割当2件** | **8-4の回収コマンドでコンテナーの中身も含めて削除** |
| 8-4 `standby` | 通常用コンテナーと送信IDの権限を用意し、送信ジョブの参照先を通常用に変更 | 手動待機を維持。段階の変更だけでは試験資源が残ります |
| 8-5 `live` | 監視と送信を定期実行し、動作確認後に対象の標準通知を切替 | 稼働を継続。ジョブの死活は標準メールで監視 |

この章は対象ごとに個別に配備します。基盤全体の再配備は不要です。[資源名・構築資材・回収範囲の一覧](../operations/japanese-monitoring.md#notification-resources)で変更対象を確認してください。

<a id="notification-link"></a>

## 8-1. 検証済みの送信ドメインを専用ACSにリンクする

[第07章](07-notification-dns.md)の4件がすべて `Verified` になったことを確認します。[第04章](04-params.md)で用意した同じ環境の `monitoring.notificationSettings.phase` を `link` に変更します。段階を進めるたびに、対象の環境と変更範囲を確認して入力検査と配備を行います。

リポジトリのルートで次のコマンドを実行します。シェルでは `"$DEPLOY_PARAMS_FILE"` を使います。PowerShell の例では最初のコマンドで入力を検査し、次のコマンドでリンク先を照合します。

```powershell
python -B scripts/deployment/lifecycle.py validate
python -B scripts/operations/link_notification_domain.py --config "$env:DEPLOY_PARAMS_FILE"
```

`ready` かつ `verified` が4の場合だけ、次のコマンドで[リンク用の資材](../../infra/modules/monitoring/notification-email-link.bicep)を増分配備します。既に `linked` なら再配備は不要です。`pending` は実行中の配備を確認し、`unverified` は07へ戻ります。`failed` は配備先や所有の不一致などを解消するまで止めます。

```powershell
python -B scripts/operations/link_notification_domain.py --config "$env:DEPLOY_PARAMS_FILE" --execute
```

監視用リソースグループ `rg-<stem>-monitor` の Azure Communication Services（ACS）で、次の点を確認します。

- `acs-<stem>-<suffix>` と Email Communication Services `email-<stem>-<suffix>` の末尾13文字と保管地域がそれぞれ一致する。
- 検証した送信ドメイン1件だけがリンクされ、ローカル認証は無効になっている。既定の送信名は `DoNotReply`。
- 専用の資源であることを確認できない場合は配備を止め、既存の共用ACSの設定を変更しない。

<a id="notification-image"></a>

## 8-2. 送信用のイメージ、宛先、権限を確認する

### 承認済みのイメージを非公開ACRへ取り込む

1. [通知用イメージの発行](../../.github/workflows/notification-image.yml)の実行結果から、審査済みの既定ブランチのコミットと、公開された `ghcr.io/hrkd83/egakumi-notification-worker@sha256:…` の組を確認します。新しい版が必要な場合は、マージ後に GitHub Actions でこのワークフローを手動実行します。発行先は GHCR です。公開イメージの読み取りができなければ、配布元で公開範囲を確認します。
2. 同じ版を取り込み済みなら、保護された `state/operations/` の取り込み記録とダイジェストを照合し、再実行を省きます。新規の場合は、取り込みの間だけ対象の非公開ACRで信頼済みサービスの例外を許可する承認と、ACRの更新・イメージ取り込み権限を確認します。
3. 例のプレースホルダーを `sha256:` から始まる確認済みのダイジェストに置き換えます。最初のコマンドで対象の所有と通信設定を確認し、`ready` の場合だけ `--execute` で取り込みます。

```powershell
$digest = '<NOTIFICATION_IMAGE_DIGEST>'
python -B scripts/operations/import_notification_image.py --config "$env:DEPLOY_PARAMS_FILE" --digest $digest
```

```powershell
python -B scripts/operations/import_notification_image.py --config "$env:DEPLOY_PARAMS_FILE" --digest $digest --execute
```

[取り込み処理](../../scripts/operations/import_notification_image.py)は公開アクセスと管理者認証を無効のまま保ち、ダイジェスト指定で `notification-worker` に登録します。既存タグは上書きしません。`imported` は取り込み成功と例外解除の確認を表します。失敗・中断時は対象ACRの `networkRuleBypassOptions` が `None` に戻ったことを最優先で確認し、今回の例外が残っていれば解除します。実行中の取り込みや同じタグの有無を確認するまで再実行しません。

取り込み記録と照合したダイジェストを `monitoring.notificationSettings.imageDigest` に指定します。8-3で両ジョブのイメージがこのダイジェストを参照し、実際に取得・起動できたことも確認します。

### 送信先と権限を確認する

1. `monitoring.operatorEmailAddresses` の全員が試験メールの受信に同意していることを確認します。先頭が宛先、残りが Bcc です。
2. [第05章](05-build-infra.md)で準備した `NotificationSenderSubnet` の `/27` が `network.subnetPrefixes.mail` に一致することと、ACR・通知用BlobへのPrivate Endpoint経路を確認します。8-3でメール送信と結果照会のために追加する許可は、このサブネットからリンク済みの専用ACS 1ホストへのHTTPS 443です。前提となるネットワークがない場合はここで止め、基盤の変更範囲を別に確認します。
3. 送信用マネージドID `id-<stem>-notify-send` に、[構築資材](../../infra/modules/monitoring/notification-sender.bicep)が専用ACS 1件の読み取り・書き込み権限を付与します。書き込みはサービス設定の変更も許可します。キー取得・削除の権限は付与しません。通信経路、権限の付与、宛先、費用について承認を確認します。[通信と認証の範囲](../operations/japanese-monitoring.md#通信と認証の範囲)

<a id="notification-probe"></a>

## 8-3. 試験メールを1通だけ送り、受信を確認する

[第04章](04-params.md)の同じ入力ファイルで `monitoring.notificationSettings.phase` を `probe` にします。8-3以降は[通知専用の配備コマンド](../../scripts/deployment/deploy_notification.py)を使います。8-4の `standby`、8-5の `live` でも、段階を変更するたびに次の計画と適用を行います。シェルでは `python3 -B` と `"$DEPLOY_PARAMS_FILE"` を使います。

<a id="notification-deploy"></a>

### 配備計画を確認する

```powershell
python -B scripts/deployment/deploy_notification.py --config "$env:DEPLOY_PARAMS_FILE"
```

対象の環境を確認し、`status=planned`、`action` が指定した段階、`deletions=0` であることを照合します。`modules` には[通知の配備](../../infra/modules/monitoring/notification-runtime.bicep)を示す `workloads` が含まれます。[専用ACSへのFirewall許可](../../infra/modules/network/notification-acs.bicep)を新設する場合は、その前に `acs` が入ります。

`probeResources=true` は試験専用の資源を配備対象に含めるという意味です。`false` でも以前の試験資源が残る場合があります。同名の既存資源の所有やキューの用途が不明な場合、前回の配備やジョブが実行中の場合は止めて確認します。

### 確認した計画を適用する

```powershell
python -B scripts/deployment/deploy_notification.py --config "$env:DEPLOY_PARAMS_FILE" --execute
```

配備結果が `status=applied` であることを確認します。`probe` では試験登録ジョブ、登録用ID、試験用コンテナーと権限割当2件を読み戻します。計画と適用の結果は `state/operations/` に `notification-deployment` の記録として残ります。メールの送受信は次の手順で別途確認します。

`requiredChapter=05` は基盤の引き渡しが未完了です。[第05章](05-build-infra.md#notification-foundation)の更新要否を確認します。その他の `status=failed` または中断時は、実際の配備結果を確認し、同じ段階で再度計画します。再配備で試験メールは送信されません。受信状況が不明なままジョブを起動し直さないでください。

### `probe` でだけ試験メールを送る

両ジョブが手動起動で、試験用コンテナー `notification-probe` を参照していることを確認します。配備だけでは試験メッセージは登録されません。次の登録ジョブが `queue.json` に書き込みます。

1. `job-<stem>-probe` を1回起動し、ログの `notification-worker:probe-queued` で試験メール1件の登録を確認します。
2. `job-<stem>-mail` を1回起動します。`notification-sender:accepted` はACSの受付、`notification-sender:succeeded` は送信処理の成功を示します。
3. 受信箱で日本語の件名、本文、試験時刻を照合します。架空の件名例は「【配信テスト】【開発】日本語の監視通知」です。ACSの受付・成功と、受信箱への到着は個別に判定します。

結果が不明な場合や未着の場合は再登録・再送を止め、[試験メールの確認手順](../operations/japanese-monitoring.md#notification-probe)に従って、処理がどこまで進んだかを調べます。

<a id="notification-standby"></a>

## 8-4. 手動待機に切り替え、試験専用の資源を回収する

受信を確認してから `phase` を `standby` に変更し、[8-3の計画と適用](#notification-deploy)を実行します。通常用コンテナー `notification-outbox` があり、送信ジョブが手動起動のまま `notification-outbox/queue.json` を参照することを確認します。`queue.json` の事前作成は不要です。

試験専用の資源5件はまだ残っています。回収時に直近の試験の実行履歴を照合するため、**回収が終わるまで登録・送信の両ジョブを起動しないでください。**

回収は[独立したコマンド](../../scripts/operations/cleanup_notification_probe.py)で行います。次の3点をすべて確認できた場合だけ実行します。

- 試験登録と試験送信の実行履歴がこの順で成功し、実行中のジョブがない。
- 該当するメールを受信し、試験キューの未処理・結果不明の通知が0件である。これらはコマンドでは判定できないため、確認した人が引数で明示する。
- `notification-probe` コンテナーにほかの用途のデータがない。**コンテナー内の全データが削除対象です。**

```powershell
python -B scripts/operations/cleanup_notification_probe.py --config "$env:DEPLOY_PARAMS_FILE" --execute --confirm-delivery --confirm-empty-queue
```

`status=absent` を確認します。5件すべてを回収した場合は `jobsRemoved=1`、`assignmentsRemoved=2`、`containersRemoved=1`、`identitiesRemoved=1` です。結果は `state/operations/` に `notification-probe-cleanup` の記録として残ります。

中断時は `standby` を維持し、[残った試験資源を確認](../operations/japanese-monitoring.md#notification-resources)してから回収を再実行します。再実行時の件数は今回削除した分だけです。通常用の送信ジョブ・環境、専用ACS、送信ドメイン、公開DNS、ACRとイメージは維持します。回収と待機を確認したら、[第09章](09-entra-api.md)に進みます。

<a id="notification-live"></a>

## 8-5. アプリの受入確認後に定期配信を開始する

**[第17章](17-verify-deployment.md)の受入確認後にここへ戻ります。** Application Gatewayの構築、ログ監視の有効化、監視対象の実績、試験メールの到着と試験資源の回収を確認します。

### 日本語の定期配信を開始する

`phase` を `live` に変更し、[8-3の計画と適用](#notification-deploy)を実行します。監視ジョブと送信ジョブは定期実行になります。既存の標準通知も継続するため、この間は同じ事象が両方から届くことがあります。

両ジョブの実行履歴、監視対象の取得結果、運用メールの送信と受信、独立した死活監視の経路を[運用手順](../operations/japanese-monitoring.md#notification-cutover)で確認します。`healthy` の記録だけではメールの到着は判断できません。不明な点があれば標準通知を維持して調査します。

<a id="notification-switch"></a>

### 動作確認後に標準通知を切り替える

`phase` は `live` のまま、次のコマンドで切替計画を確認します。

```powershell
python -B scripts/deployment/deploy_notification.py --config "$env:DEPLOY_PARAMS_FILE" --switch-alerts
```

`status=planned`、`action=switch`、対象件数 `targeted` と変更件数 `changes` を確認し、[切替対象のルール](../../scripts/deployment/helpers/notification_alerts.py)と[通知経路の分担](../operations/japanese-monitoring.md#二重送信の防止)を照合します。`--confirm-health` は独立した死活監視、日本語の定期配信、メールの受信を確認した場合だけ指定します。

```powershell
python -B scripts/deployment/deploy_notification.py --config "$env:DEPLOY_PARAMS_FILE" --switch-alerts --execute --confirm-health
```

適用結果 `status=applied` の `changes` は適用前に数えた件数です。切替計画を取り直して `changes=0` を確認します。日本語で配信する事象の標準通知が外れ、ジョブの死活監視用 `ag-<stem>-notification-health` の標準メールが維持されていることを確認します。問題があれば[標準通知の復元手順](../operations/japanese-monitoring.md#notification-cutover)に従います。確認後、[第17章で構築記録を保管します](17-verify-deployment.md#構築記録を保管する)。

`live` のまま[第05章の基盤を再適用](05-build-infra.md#notification-foundation)できるのは、対象の標準通知がすべて切替済みの場合です。切替前、切替途中、復元中、復元後は基盤の再適用を止め、通知の状態を先に確認します。
