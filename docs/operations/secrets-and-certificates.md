# 証明書と運用資格情報を更新する

このページでは公開TLS、DNS用の資格情報、FirewallのTLS検査用CAを扱います。Entraアプリのフェデレーション資格情報は [フェデレーション資格情報の運用](portal-authentication.md) を参照してください。

[共通手順](common.md) · [Entra準備](../../README.md#新規クローンから構築する) · [運用テスト](../testing/operations-tests.md)

構築済み環境の通常更新に使う。共通手順で同じparams・state・資源IDを照合する。
公開TLS用のスクリプトは既定で計画を保護記録へ保存する。内容を確認してから
同じコマンドに`--execute`を付けて反映する。資材・ローカル検証と、実環境への反映・受入の結果を区別する。

## 証明書 Job の正常通知を確認する

正常通知は `rg-<stem>-monitor` の Azure Monitor アクション グループ `ag-<stem>-cert` から、構築時に指定した監視メールアドレスへ送信します。受信設定を確認し、各 Job が自動実行された後、`law-<stem>` の `ContainerAppConsoleLogs` にある `certificate-maintenance:` の結果と受信メールを照合します。障害、期限接近、Firewall CA の切り戻しは既存の `ag-<stem>-ops` で扱います。

| 実行 | 正常通知の内容 |
| --- | --- |
| 公開 TLS Job の定期実行 | 現行証明書を確認して継続利用した結果、または新しい証明書を Key Vault へ登録して検証した結果 |
| Firewall CA の日次確認 | 更新不要、更新を依頼済み、または依頼待ち・更新処理中の状態 |
| Firewall CA の署名 Job | 発行した中間 CA を Key Vault で検証し、適用候補として記録した結果 |
| Firewall CA の適用 Job | Firewall Policy の切り替え後に検査経路とバックエンドの正常性を確認し、稼働中参照を確定した結果 |

Firewall CA の署名・適用 Job は5分間隔で処理対象を確認します。対象がない回の状態はログに記録されます。公開 TLS の登録通知が確認する範囲は Key Vault までです。Application Gateway の公開 HTTPS 配信は後述の手順で照合できます。正常通知のルールは公開 TLS と Firewall CA に各1件あり、どちらも Azure Monitor の1分間隔のログ通知として課金されます。 [Azure Monitor の個別ログ通知](https://learn.microsoft.com/azure/azure-monitor/alerts/alerts-create-simple-alert)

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

Azure ポータルで既存の `law-<stem>` Log Analytics ワークスペースの `ContainerAppConsoleLogs` と各 Job の実行履歴を確認できます。更新失敗や切り戻しが通知されたら、最後に確定した側と Firewall Policy の現在値、バックエンド正常性を照合します。

事前確認で失敗した操作や Azure が HTTP 401・403・429 で拒否した要求は、次回の実行で再試行できます。Firewall Policy または Key Vault への書き込み結果を照合できないときは、自動再送を停止します。保護された状態記録に残る処理段階と、対象リソースの現在値や操作履歴を確認します。

管理者が切り替え対象の Firewall Policy を編集する場合は、更新 Job の実行中でないことを確認します。Blob リースは Job 同士の処理を調整します。Azure ポータルや他のデプロイの Policy 書き込みには別の排他が必要です。通常の証明書更新は AZD と構築端末の保護 params に依存しません。

日次 Job はルート CA の残り有効期間が485日以下の場合も通知します。ルート CA 自体を更新する場合は信頼の変更として扱い、新旧ルートの信頼配備、中間 CA の切り替え、バックエンド検証、旧ルートの信頼回収を計画します。
