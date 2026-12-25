# 08. 日本語の監視通知を配備する

前：[07. 送信ドメインのDNS検証](07-notification-dns.md) · [README](../../README.md#新規クローンから構築する) · 次：[09. egakumi-apiを登録](09-entra-api.md)

**8-3の1回の適用で、既存の標準メールを止めて日本語の定期配信を開始します。** 第17章の後に戻って切り替える作業はありません。試験用の資源は作成せず、模擬発報・重複・復旧・実際の受信は[全アラート試験](../testing/notification-alerts.md)で確認します。

| 手順 | 何をするか | 済んでいる場合 |
| --- | --- | --- |
| 8-1 | DNS検証済みのドメインを専用ACSにリンクする | 同じドメインのリンクを確認して8-2へ |
| 8-2 | 監視・送信・死活確認に共通のイメージを非公開ACRに取り込み、宛先と権限を確認する | 同じダイジェストなら取り込みを省略 |
| 8-3 | 通知専用コマンドで運用資源を配備し、標準メールから日本語メールへ切り替える | 適用記録と稼働状況、標準メールの経路を照合する |

[第05章](05-build-infra.md#notification-foundation)のネットワークと配備出力 `notificationPlan` を使います。この章では `azd up` を実行しません。新規構築では第05章から対象ルールに標準メールを設定しません。旧構成の環境では既存のルールと送信先を照合し、この資材が管理する標準メールの経路だけを外します。アクショングループ本体、監視ルール、履歴は削除しません。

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

取り込み記録と照合したダイジェストを `monitoring.notificationSettings.imageDigest` に指定します。8-3で3ジョブのイメージがこのダイジェストを参照し、実際に取得・起動できたことも確認します。

### 送信先と権限を確認する

証明書日報を含むすべての日本語通知にHTML版とテキスト版があり、件名と本文のサマリーに `productName` と `environmentName` を表示します。`portal.azure.com` で対象リソースを開くリンクにはリソースIDが含まれます。宛先はこの情報を共有できる相手に限定します。リンク先の閲覧には別途Azureの権限が必要です。

1. `monitoring.operatorEmailAddresses` の全員が運用メールの受信に同意していることを確認します。先頭が宛先、残りが Bcc です。
2. [第05章](05-build-infra.md)で準備した `NotificationSenderSubnet` の `/27` が `network.subnetPrefixes.mail` に一致することと、ACR・通知用BlobへのPrivate Endpoint経路を確認します。8-3でメール送信と結果照会のために追加する許可は、このサブネットからリンク済みの専用ACS 1ホストへのHTTPS 443です。前提となるネットワークがない場合はここで止め、基盤の変更範囲を別に確認します。
3. 送信用マネージドID `id-<stem>-notify-send` に、[構築資材](../../infra/modules/monitoring/notification-sender.bicep)が専用ACS 1件の読み取り・書き込み権限を付与します。書き込みはサービス設定の変更も許可します。キー取得・削除の権限は付与しません。通信経路、権限の付与、宛先、費用について承認を確認します。[通信と認証の範囲](../operations/japanese-monitoring.md#通信と認証の範囲)


<a id="notification-deploy"></a>

## 8-3. 日本語の定期配信を開始し、既存の標準メールを止める

同じ入力の `monitoring.notificationSettings.phase` を `live` にします。`monitoring.enableLogAlerts` は `true` が必要です。配備後は実際の異常、重要な変更、証明書日報が登録済みの宛先へ届き得ます。未配備のアプリや初回の日次結果の有無も考慮して、対象と開始時刻を確認します。

### 変更計画を読む

```powershell
python -B scripts/deployment/lifecycle.py validate
python -B scripts/deployment/deploy_notification.py --config "$env:DEPLOY_PARAMS_FILE"
```

- `status=planned`、`action=live`、`deletions=0` と対象環境を確認します。計画ではAzureの設定を変更しません。
- `modules` の `workloads` は[通知用資源](../operations/japanese-monitoring.md#notification-resources)です。必要な場合だけ、その前に `acs` で[専用ACSへの通信](../../infra/modules/network/notification-acs.bicep)を許可します。
- `alerts.targeted` は[基盤側の対象ルール](../../scripts/deployment/helpers/notification_alerts.py)の件数、`alerts.changes` はそのうち変更が必要な件数です。`healthRoutesToDetach` は別に `workloads` で管理する死活ルールのうち、標準メールの経路を外す件数です。
- `delivery` は現在の送信状態です。`unconfigured` はジョブ未配備、`legacy` は切替制御のない旧版、`paused` は保留中、`live` は配信有効です。`scheduled` は運用3ジョブがすべて定期実行に設定されているかを示します。変更件数がともに0件でも、初回配備や保留からの再開には適用が必要です。

### 計画を1回適用する

```powershell
python -B scripts/deployment/deploy_notification.py --config "$env:DEPLOY_PARAMS_FILE" --execute
```

[配備コマンド](../../scripts/deployment/deploy_notification.py)が同じ環境のロックを保持し、次を順番に実行します。

1. 配備先、ドメインと通信、既存資源の所有、送信先を照合し、運用資源を増分配備します。初回と切替中は日本語メールの送信を保留します。
2. 監視・送信・死活確認の3ジョブについて、死活ルールと実行履歴、ログを最長20分待って確認します。各ジョブで、配備後かつ直近15分に開始した定期実行のうち、成功した実行と同じ実行名の正常ログが1件以上必要です。ログの到着が次の実行より遅れても照合できます。対象期間の実行に失敗がある場合や、直近15分に失敗ログが残っている場合は切り替えません。
3. 既存の対象ルールを再照合し、標準メールへの紐付けを外します。対象を読み戻し、変更残が0件であることを確認して送信を有効にします。別の切替コマンドはありません。

`status=applied`、`scheduled=true`、`delivery=live` を確認します。`alerts.changes` と `healthRoutesToDetach` は**適用前**の件数です。`deliveryVerified=false` は受信箱を検査していないことを表します。記録は同じ環境の `state/operations/` の `notification-deployment` です。確認後、[第09章](09-entra-api.md)へ進みます。

### 中断・不一致の場合

Azure の増分配備が成功しても、ジョブの動作確認と通知の切り替えが残っています。まず、次の順で停止位置を確認します。

| 確認結果 | 停止位置と次の確認 |
| --- | --- |
| 増分配備が失敗、または定期ジョブが3件そろっていない | 資源の配備中です。作成済みのジョブが動いていても、失敗した子の配備履歴を確認します。 |
| 増分配備が成功し、3ジョブが定期実行、配信は `paused` | 各ジョブの実行とログ、標準メールの経路の残数を確認します。経路の一部だけが解除済みの場合もあります。 |
| 配信が `live` | 適用記録、3ジョブの正常実行、標準メールの変更残が0件であることを照合します。実受信は別途確認します。 |

`requiredChapter=05` なら[基盤の引き渡し](05-build-infra.md#notification-foundation)を確認します。ほかの失敗や中断時は[中断時の確認と再開](../operations/japanese-monitoring.md#notification-cutover)に従います。Azureの変更は複数の操作に分かれ、途中の変更は自動で元に戻りません。未確認のまま切替済みと判断しないでください。
