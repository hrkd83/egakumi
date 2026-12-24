# 07. 通知用の送信ドメインを公開DNSで検証する

前：[06. 基盤の構築結果を確認する](06-verify-infra.md) · [README](../../README.md#新規クローンから構築する) · 次：[08. 通知の配備と試験メールの受信確認](08-notification-delivery.md)

[第05章](05-build-infra.md#foundation-deployment)の `prepare` で送信ドメインを作成し、[第06章](06-verify-infra.md)で配備結果を確認した後に実施します。Azureの構築担当と公開DNSの管理担当が、以下の4件を登録・検証します。この章ではメール送信を開始しません。

既に4件が検証済みで、同じ専用ACSにリンク済みの場合は、設定と検証結果を照合して既存レコードを維持します。送信用ネットワークの追加だけでDNSの登録やリンクをやり直す必要はありません。[リンク済み環境の更新手順](05-build-infra.md#notification-foundation)

<a id="notification-dns"></a>

## 7-1. 対象の送信ドメインと公開ゾーンを確認する

1. Azureポータルで監視用リソースグループ `rg-<stem>-monitor` の Email Communication Services `email-<stem>-<suffix>` を開きます。保管地域と送信ドメインが[第04章](04-params.md)の `monitoring.notificationSettings` に一致することを確認します。既存環境で設定を省略していた場合は、第04章から準備します。
2. 送信ドメインを開き、所有権検証用の名前と値を確認します。保護された作業記録と承認済みの連絡経路だけで検証情報を扱います。
3. [第02章](02-public-dns.md)で確認した公開ゾーンと既存のレコードを再確認します。たとえば、架空の `gateway.example.com` と `portal.example.com` がある場合、同じ親ドメインの `alerts.example.com` を通知専用に使います。既存のWeb用レコード、メール設定、ACME検証用のCNAMEは維持します。

## 7-2. Azureが指定する4件を登録・検証する

公開DNSの管理担当が、Azureポータルに表示された名前と値を登録します。DNSサービスがゾーン名を自動付加するときは、登録後の完全な名前がAzureの指定と一致するように入力します。委任先がある場合は担当するゾーンを確認してください。

| 順番 | Azureの検証項目 | 公開DNS | 確認すること |
| --- | --- | --- | --- |
| 1 | `Domain` | 所有権確認用のTXT | 同じ名前に既存のTXTがあれば値を保持して追加する。Azureで所有権を検証してから次に進む |
| 2 | `SPF` | 送信元認証用のTXT | 同じ名前でSPFを複数定義しない。既存の送信元があれば設定を確認し、承認された1つのSPFにまとめる |
| 3 | `DKIM` | 署名検証用のCNAME | 1件目の名前と参照先が対になっていることを確認する |
| 4 | `DKIM2` | 署名検証用のCNAME | 2件目の名前と参照先を確認する。既存のレコードと競合したら上書きせずに止める |

各レコードが公開DNSから引けるようになったら、送信ドメインの画面で該当する項目を検証します。反映待ちの場合は、公開されている名前と値、ゾーンの委任先、TTLを確認します。[Microsoftの独自ドメイン検証手順](https://learn.microsoft.com/azure/communication-services/quickstarts/email/add-custom-verified-domains)

## 7-3. 4件の検証結果を引き継ぐ

**`Domain`、`SPF`、`DKIM`、`DKIM2` のすべてが `Verified` になったら完了です。** 未検証の項目が残る間は `phase` を `prepare` に保ちます。対象と4件の検証結果を `.local/<environment>/evidence/07/` に記録し、通知の配備担当に引き継ぎます。検証後もメール用のDNSレコードを維持します。

次：[08. 通知の配備と試験メールの受信確認](08-notification-delivery.md)
