# 公開TLSと運用資格情報を更新する

Entraアプリのフェデレーション資格情報は [フェデレーション資格情報の運用](portal-authentication.md) を参照してください。このページでは公開TLSとDNS用の資格情報を扱います。

[共通手順](common.md) · [Entra準備](../../README.md#新規クローンから構築する) · [運用テスト](../testing/operations-tests.md)

構築済み環境の通常更新に使う。共通手順で同じparams・state・資源IDを照合する。
以下のスクリプトは既定では計画だけを保護記録へ保存する。内容を確認してから
同じコマンドに`--execute`を付けて反映する。実環境への反映と受入を行うまでは、
資材・ローカル検証と実測を区別する。日常の証明書確認・更新・同期はこのページの運用コマンドで行う。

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
