# 証明書と運用資格情報を更新する

このページでは公開TLS、DNS用の資格情報、FirewallのTLS検査用CAを扱います。Entraアプリのフェデレーション資格情報は [フェデレーション資格情報の運用](portal-authentication.md) を参照してください。

[共通手順](common.md) · [Entra準備](../../README.md#新規クローンから構築する) · [運用テスト](../testing/operations-tests.md)

構築済み環境の通常更新に使う。共通手順で同じparams・state・資源IDを照合する。
公開TLS用のスクリプトは既定で計画を保護記録へ保存する。内容を確認してから
同じコマンドに`--execute`を付けて反映する。資材・ローカル検証と、実環境への反映・受入の結果を区別する。

## 証明書 Job の正常通知を確認する

[第08章](../setup/08-notification-delivery.md)の配備後は、[日本語の監視通知](japanese-monitoring.md)で証明書の日報と異常・復旧を確認します。正常時は、日本時間9時30分以降の最初の監視で作成する日報1通に、公開TLS、中間CA、ルートCAの残日数や更新状況をまとめます。

各Jobの実行後、`log-<stem>` の `ContainerAppConsoleLogs` にある `certificate-maintenance:` の結果と日報を照合します。署名・適用などの実行単位の詳細はログで確認します。未着・重複の確認は[全アラート試験](../testing/notification-alerts.md)を参照してください。

| 実行 | ログで照合する内容 |
| --- | --- |
| 公開 TLS Job の定期実行 | 現行証明書を確認して継続利用した結果、または新しい証明書を Key Vault へ登録して検証した結果 |
| Firewall CA の日次確認 | 更新不要、更新を依頼済み、または依頼待ち・更新処理中の状態 |
| Firewall CA の署名 Job | 発行した中間 CA を Key Vault で検証し、適用候補として記録した結果 |
| Firewall CA の適用 Job | Firewall Policy の切り替え後に検査経路とバックエンドの正常性を確認し、稼働中参照を確定した結果 |

Firewall CA の署名・適用 Job は5分間隔で処理対象を確認します。対象がない回の状態もログに記録されます。公開 TLS の登録結果は Key Vault までの確認です。Application Gateway の公開 HTTPS 配信は次節で照合します。

公開 TLS と Firewall CA の正常終了を個別に記録する Azure Monitor のルールは各1件です。メール送信先を外しても、[個別ログアラート](https://learn.microsoft.com/azure/azure-monitor/alerts/alerts-create-simple-alert)の評価料金は発生します。

## TLS証明書を更新し、公開HTTPSまで確認する

入口は[certificate.py](../../scripts/operations/certificate.py)です。保護された基盤の配備記録に記録された公開TLS用Key Vaultと、構築済みの公開TLS Job、AppGWの版なし参照、公開ホストを照合します。コマンドは既定で計画を表示します。内容を確認して実際に操作する場合は、同じコマンドに`--execute`を付けます。
専用ACA Jobの結果には公開証明書の情報だけを含めます。 [証明書用Job](certificate-jobs.md)

1. まず次を計画・反映する。実行時は専用ACA Jobで公開証明書の情報を
   読み、Gateway／PortalのHTTPS443のSNI・信頼を検証する。
   `public-tls-verified`は、KVの現在leafと実TLSが一致した場合だけ記録する。
   実行の識別子と結果を保護記録へ保存し、応答不明時は同じ実行を照合する。

```sh
python3 -B scripts/operations/certificate.py --config "$DEPLOY_PARAMS_FILE" --stage check
```

2. 期限に従う通常更新は次を計画・反映する。標準workerは12時間ごとに確認し、残り30日以内に
   更新する。十分な有効期間がある場合は既存leafを再利用し、不要な新規発行を行わない。

```sh
python3 -B scripts/operations/certificate.py --config "$DEPLOY_PARAMS_FILE" --stage renew
```

3. 期限前に計画更新する場合は上記へ`--rotate`を付ける。スクリプトが確認した現在leafを
   既存workerの`RotateFromThumbprint`へ渡し、新しい正常leafになったことを確認する。
   指定済みの公開thumbprintと照合したい場合は、代わりに`--thumbprint`を使う。
4. 更新後はAppGWの既存タグを保持したETag付きの作業用タグ更新でKVを再確認させ、
   作業用タグを戻す。変更前のタグとETagは保護記録へ保存する。参照変更や全体再配備で
   同期しない。[AppGWの取得仕様](https://learn.microsoft.com/azure/application-gateway/key-vault-certs#supported-certificates)
5. AppGW更新を有限時間で読み、公開Gateway・PortalのHTTPS443の実TLS leaf・信頼・ホスト名が
   現在KVと一致することを確認する。KVの版が増えたことだけで完了にしない。
   通常APIとPortalログインも確認する。
6. workerは成功したが同期で止まった場合は、元のACA Job実行・同期結果・参照を読む。
   正常な証明書を再発行せず、必要なら`--stage sync`を計画・反映してAppGW同期とTLS観測を
   行う。`check`で新版の配信を確認できた場合は追加更新しない。応答が不明な要求は、
   元の結果を確認してから再開する。

APIMのHTTPS保守には、Private DNSで内部VIPへ解決される標準`*.azure-api.net`名を
HostとSNIに使用する。APIMはMicrosoftが管理する既定証明書を使う。公開TLS Jobの同期対象はAppGWの公開ホストと証明書。
[APIM標準Gateway名](https://learn.microsoft.com/azure/api-management/configure-custom-domain)・
[内部VNetのDNS](https://learn.microsoft.com/azure/api-management/api-management-using-with-internal-vnet)

**異常時：** worker・DNS・KV・サービス同期のどこで止まったかを保護記録で特定する。
実行中や応答不明のJob開始要求・AppGW更新要求を繰り返さず、旧証明書の有効な版を保持する。
DNS権限・Key Vault権限と経路・ACAのスケジュール・参照の対象だけを修正してから再試行する。
公開側が旧版なら、再発行する前に同期を確認する。作業用タグ復元が未完了なら、現在の
タグとETagを読み、同時変更を消さず該当タグだけを戻す。ログや秘密の一括取得は不要。

## DNS用マネージドIDと権限を更新する

公開TLS Jobは検証専用ゾーンのリソースIDとCNAME宛先からTXTを指定し、DNS用UAMIで操作します。ID変更時は、新しいIDへ[検証専用ゾーンのTXT操作ロール](../setup/03-dns-identity.md#4-検証専用ゾーンのtxt操作権限を割り当てる)を割り当て、`certificate.azureDnsManagedIdentityResourceId`を更新します。

検証先の変更時は[DNS事前準備](../setup/02-public-dns.md)に従い、検証専用ゾーンへのNS委任と、2件のチャレンジ用CNAMEの宛先をDNS担当者と照合します。`certificate.azureDnsValidationZoneResourceId`と`certificate.azureDnsChallengeAliases`に対応する値を設定します。DNS用Subscriptionを変更する場合は、公開ゾーンと検証専用ゾーンを同じ変更先に揃えます。

ID・検証先の変更は、同じ環境への[基盤設定の反映](../setup/05-build-infra.md)で公開TLS Jobへ適用します。Jobの設定とHTTPS配信を照合し、実際に新しいID・検証先で更新できることを確認してから旧権限を回収します。外部管理の公開ゾーン・検証専用ゾーン・CNAME・DNS用IDは基盤の撤去後も管理します。

## FirewallのTLS検査用CAを監視・更新する

Firewall は中間 CA で Application Gateway とプライベートバックエンドの間の TLS を検査します。Application Gateway は環境固有のルート公開証明書を信頼します。公開用の Let's Encrypt 証明書は引き続き専用の `caj-<stem>-tls` が更新します。 [構成と権限](../reference/architecture/firewall-ca-lifecycle.md)

### 通常の更新

日次 Job は稼働中の中間 CA の残り有効期間が90日以下になると更新を依頼します。署名 Job は非使用側の名前に新しい鍵と証明書を作ります。適用 Job は Firewall Policy の CA 名とバージョン付き URI を更新し、検査経路の証明書と Application Gateway のバックエンドを確認してから確定します。日次 Job、署名 Job、適用 Job は `rg-<stem>-svc` の Firewall CA 専用 Container Apps 環境にあります。

dev・stg では、稼働中もそれぞれ3日・7日間隔で短サイクル検証を継続します。確定した切り替えは適用 Job の `rotated` と、Blob 状態の稼働中スロット・Secret バージョンで確認します。`restored` は切り戻しを表します。 [実行条件](../reference/architecture/firewall-ca-lifecycle.md#devstg-の短サイクル検証)

Azure ポータルで既存の `log-<stem>` Log Analytics ワークスペースの `ContainerAppConsoleLogs` と各 Job の実行履歴を確認できます。更新失敗や切り戻しが通知されたら、最後に確定した側と Firewall Policy の現在値、バックエンド正常性を照合します。

事前確認で失敗した操作や Azure が HTTP 401・403・429 で拒否した要求は、次回の実行で再試行できます。Firewall Policy または Key Vault への書き込み結果を照合できないときは、自動再送を停止します。保護された状態記録に残る処理段階と、対象リソースの現在値や操作履歴を確認します。

管理者が切り替え対象の Firewall Policy を編集する場合は、更新 Job の実行中でないことを確認します。Blob リースは Job 同士の処理を調整します。Azure ポータルや他のデプロイの Policy 書き込みには別の排他が必要です。通常の証明書更新は AZD と構築端末の保護 params に依存しません。

### ルート CA の自動更新を有効にする前に

ルート CA の自動更新は開発中で、既定は無効です。対象環境で対応イメージ、権限、ジョブ設定を確認するまで、自動更新を前提にしないでください。[設計と各段階の確認条件](../reference/architecture/firewall-ca-lifecycle.md#ルート-ca-の世代交代)を参照してください。

1. [公開ワークフロー](../../.github/workflows/firewall-ca-image.yml)で対応するイメージを公開し、取得可能なことを確認します。レビュー済みのダイジェストを[配備資材](../../scripts/deployment/firewall_ca.py)の `WORKER_IMAGE_DIGEST` と `ROOT_ROTATION_DIGESTS` に登録します。対応イメージ未登録の状態での有効化は拒否されます。
2. 対象環境の管理者と、署名 Job の鍵版作成、適用 Job の署名鍵公開部分・日次確認記録の読取、Application Gateway の書込と関連付けの権限を確認し、追加の承認を受けます。Portal 側の固定ヘルスチェックへの検査経路も確認します。
3. 対象環境の稼働中のルート CA の期限を確認します。残り910日以下なら、有効化後の最初の署名 Job から切り替えが始まる可能性があります。新旧ルートの併用中は基盤を再配備せず、進行中の更新を先に照合します。
4. 承認した環境の保護された params で `network.firewallRootRotationEnabled` を `true` に指定し、[第05章](../setup/05-build-infra.md)に沿って定期 Job へ反映します。[第06章](../setup/06-verify-infra.md#ルート-ca-の自動更新を選択した場合の確認)で配備出力と各 Job の設定を照合し、配備時刻を[日次確認](#firewall-ca-daily-check)に引き継ぎます。

**世代交代の受入試験**は、検証用の環境で有効化した後に行います。更新条件を満たすルート CA を使い、API・Portal の両経路で新しいチェーンと HTTPS 通信を確認します。切り替えから24時間以上経過し、翌日以降の日次確認が成功してから旧信頼を解除し、両経路を再確認します。切り戻しも別に検証します。本番の稼働証明書の期限は試験用に変更しません。

<a id="firewall-ca-daily-check"></a>

### Firewall CA の日次実行と有効期限を確認する

日次 Job は毎日、日本時間の9時に起動します。実行後に次の項目を確認します。初回は第06章で記録した配備時刻より後の最初の定期実行を選びます。

1. Azure ポータルで日次 Job（`scheduler`）の実行履歴を開き、該当する実行が `Succeeded` であることを確認します。署名・適用 Job の実行履歴とは区別します。
2. `log-<stem>` の `ContainerAppConsoleLogs` を対象の Container Apps 環境、日次 Job、実行時間帯で絞り込みます。同じ実行の完了を示す `renewalCheck` の行と、`firewallCa` が `root` の行を確認します。両方の `rootRotationEnabled` が配備設定と一致することを確認します。自動更新を有効にした場合は両方とも `true` です。
3. `firewallCa` が `root` と `intermediate` の各行で `expiryStatus` と `expiresUnix`（Unix 秒）を確認します。ルート CA と稼働中の中間 CA の有効期限と実行時点の残り日数を、実行日時、結果、自動更新の有効状態とともに対象環境の保護された運用記録に残します。
4. 実行失敗、ログ欠落、設定の不一致、期限不明（`unknown`）の場合は、実行履歴、ログの取り込み状況、Job の設定を調査します。失敗時にも期限の行が出るため、期限だけで成功と判定しません。期限接近（`near-expiry`）や期限切れ（`expired`）の場合は、該当する CA の更新状況を確認します。確認のために更新や世代交代を強制しません。

### ルート CA の更新を監視する

- **自動更新が有効**な環境では、署名 Job はルート CA の残り910日以下で新しいルートの発行を開始できます。未着手の中間 CA 更新も新ルートでの発行にまとめます。切り替え後は24時間以上、旧ルートも信頼します。日本時間で切り替えの翌日以降に同じ世代の日次確認が成功し、両バックエンドの実通信を確認できるまで旧信頼の解除を待ちます。`root-completed` と記録された世代を照合し、Gateway の信頼先が新ルート1件になっていることを確認します。
- **残り850日以下で警告、790日以下で重大**となります。新しい中間 CA の発行に必要な期間を確保できる目安までそれぞれ約120日、約60日あります。自動更新が有効なら処理の進捗を調べ、異常が続く場合は原因を調査します。自動更新が無効なら移行計画と権限の準備状況を確認します。
- **730日間の有効期間を確保できない場合**は旧ルートでの中間 CA 発行を止めます。中間 CA の期限よりルート CA の期限が1秒以上後になる必要があります。稼働中の証明書は元の期限まで有効です。発行が止まったときは新ルートの発行状況、稼働中の中間 CA の残り日数、保留中の CSR と署名・結合の記録を確認してください。
- **切り戻し**が発生したら、旧 Policy と実通信が復旧したこと、新しい信頼の解除が完了したことを確認します。`root-restored` は更新未完了を表します。原因調査と再開方法の確認が必要です。
- **応答不明**の場合、同じ鍵作成、Policy 更新、Gateway 更新の再送は避けます。保護された状態の処理段階を読み、対象の鍵バージョン、現在の Policy、Gateway の信頼先、Azure の操作履歴を照合します。状態 Blob は削除しません。

新旧の信頼が併存する間は、別作業による Application Gateway の再配備を避けます。自動更新を無効化する場合は進行中の更新と有効な世代を確認し、追加した権限と検査経路の回収を個別に計画してください。増分配備で `false` を指定しても残存権限が自動で消える保証はないため、有効化済みの配備記録があるときは単純な切り替えを停止します。
