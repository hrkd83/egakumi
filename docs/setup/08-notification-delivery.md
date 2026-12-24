# 08. 通知を配備し、日本語メールの受信を確認する

前：[07. 送信ドメインのDNS検証](07-notification-dns.md) · [README](../../README.md#新規クローンから構築する) · 次：[09. egakumi-apiを登録](09-entra-api.md)

初回構築では、この章で試験メールを1通送り、試験専用の資源を回収して `standby` で待機します。**定期配信の開始は[第17章](17-verify-deployment.md)のアプリ受入確認後です。** 試験中は既存の Azure Monitor 標準メールを維持します。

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
2. 送信専用の `NotificationSenderSubnet` に使う `/27` を確認します。空き範囲からの自動割り当てを使うか、[第04章](04-params.md)で `network.subnetPrefixes.mail` を指定します。ACRと通知用BlobはPrivate Endpointを使います。メール送信と結果照会に使う公開APIへの許可は、送信専用サブネットから専用ACSの1ホストへのHTTPS 443に限定します。
3. 送信用マネージドID `id-<stem>-notify-send` に、[構築資材](../../infra/modules/monitoring/notification-sender.bicep)が専用ACS 1件の読み取り・書き込み権限を付与します。書き込みはサービス設定の変更も許可します。キー取得・削除の権限は付与しません。通信経路、権限の付与、宛先、費用について承認を確認します。[通信と認証の範囲](../operations/japanese-monitoring.md#通信と認証の範囲)

<a id="notification-probe"></a>

## 8-3. 試験メールを1通だけ送り、受信を確認する

`phase` を `probe` にして通常運用にも使う送信環境と、試験メールの登録専用ジョブを配備します。ここからの配備は同じ環境の基盤を更新します。専用サブネット、NSG、ルート、Firewall、内部の送信環境、IDと権限は通常運用にも使います。試験専用は登録ジョブ、登録用ID、試験用コンテナーとそこへの権限です。DNSやEntraアプリの再登録は不要です。

`probe`、`standby`、`live` で段階を進めるときはその都度、次の2コマンドを順に実行します。終了コードが0以外なら先へ進まず、[配備記録と再開手順](06-verify-infra.md)を確認します。配備中の重複起動を避けてください。

```powershell
python -B scripts/deployment/lifecycle.py validate
if ($LASTEXITCODE -ne 0) { throw '入力検査に失敗しました' }
azd provision --environment "$env:DEPLOY_ENVIRONMENT"
```

```sh
python3 -B scripts/deployment/lifecycle.py validate && azd provision --environment "$DEPLOY_ENVIRONMENT"
```

両ジョブが手動起動であり、試験用の `notification-probe/queue.json` を使うことを確認します。

1. `job-<stem>-probe` を1回起動し、ログの `notification-worker:probe-queued` で試験メール1件の登録を確認します。
2. `job-<stem>-mail` を1回起動します。`notification-sender:accepted` はACSの受付、`notification-sender:succeeded` は送信処理の成功を示します。
3. 受信箱で日本語の件名、本文、試験時刻を照合します。架空の件名例は「【配信テスト】【開発】日本語の監視通知」です。ACSの受付・成功と、受信箱への到着は個別に判定します。

結果が不明な場合や未着の場合は再登録・再送を止め、[試験メールの確認手順](../operations/japanese-monitoring.md#notification-probe)に従って、処理がどこまで進んだかを調べます。

<a id="notification-standby"></a>

## 8-4. 手動待機に切り替え、試験専用の資源を回収する

受信を確認してから `phase` を `standby` に変更し、[8-3の配備](#notification-probe)を実行します。送信ジョブの参照先が通常用の `notification-outbox/queue.json` に変わり、手動起動のままであることを確認します。試験用ジョブの実行が終了したことを確認し、試験専用のジョブ、キュー、IDと権限を明示的に回収します。段階を変更しただけで削除済みと判断しないでください。

試験の登録と送信の実行履歴が成功し、未処理・結果不明の通知が0件であることを確認できた場合に限り、次を実行します。確認できない場合は回収を保留します。試験用コンテナーの内容は削除対象です。

```powershell
python -B scripts/operations/cleanup_notification_probe.py --config "$env:DEPLOY_PARAMS_FILE" --execute --confirm-delivery --confirm-empty-queue
```

`status` が `absent` であることを確認します。通常用の送信ジョブと送信環境、専用ACS、送信ドメイン、公開DNS、ACRとイメージは維持します。回収結果と待機状態を確認したら、[第09章](09-entra-api.md)に進みます。

<a id="notification-live"></a>

## 8-5. アプリの受入確認後に定期配信を開始する

**[第17章](17-verify-deployment.md)の受入確認後にここへ戻ります。** Application Gatewayの構築、ログ監視の有効化、監視対象の実績、試験メールの到着、試験専用資源の回収を確認します。送信環境の作成後は、送信用サブネットのない試行段階 `job` へ戻さないでください。`notification-worker:healthy` だけでは、各監視対象の正常性や受信は判断できません。

`phase` を `live` に変更し、[8-3の配備](#notification-probe)で日本語の定期配信の開始と、対応するAzure Monitor標準ルールからの切替を同じ作業で行います。独立した死活監視のアクショングループ `ag-<stem>-notification-health` からの標準メールは維持します。監視ジョブと送信ジョブの実行履歴、死活監視の経路、運用メールの受信結果をそれぞれ確認します。[日本語の監視通知の運用手順](../operations/japanese-monitoring.md)

稼働中のジョブがある場合、入力の段階を戻すだけでは停止しません。逆方向の変更は配備前の検査で拒否します。送信停止時はジョブのスケジュール、未送信分、標準通知の復元を一緒に確認します。

定期配信の確認が済んだら、[第17章で構築記録を保管します](17-verify-deployment.md#構築記録を保管する)。
