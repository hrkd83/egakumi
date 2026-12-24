# 共通基盤の構築資材

[main.bicep](main.bicep) が `azd up` の入口です。[main.bicepparam](main.bicepparam) は構築フックが生成した入力を渡します。事前登録用の名前とリダイレクトURIは [registration-names.bicepparam](registration-names.bicepparam) から計算します。

| 資材 | 担当範囲 |
| --- | --- |
| [config](config/) | 検証・本番の標準設定と、標準設定・合成済み設定に対応するJSON Schema。初回構築では準備コマンドで選んだprofileの標準値を参照 |
| [firewall-ca](modules/firewall-ca/) | Firewall の TLS 検査用 CA の [初回発行](modules/firewall-ca/bootstrap.bicep)、[定期更新 Job](modules/firewall-ca/runtime.bicep)、検証通信と監視 |
| [network](modules/network/) | VNet、[サブネットの命名](modules/network/subnet-names.json)、Firewall、経路、Private Endpoint、[NSGの現行ルール](modules/network/nsg/) |
| [ingress](modules/ingress/) | App Gateway、WAF、公開TLS参照。初回発行後に [public-ingress.bicep](modules/ingress/public-ingress.bicep) で構築 |
| [services](modules/services/) | APIM、Foundry、業務用とAPIM専用のKey Vault、共通SQL、サービス間の権限 |
| [container-apps](modules/container-apps/) | PortalとCredential Brokerの実行環境、共用ACR、内部DNS |
| [certificates](modules/certificates/) | 証明書用ID、Vault、実行環境、ネットワーク、[初回発行と更新のJob](modules/certificates/certificate-jobs.bicep) |
| [management](modules/management/) | 管理VM、保守時のロール、OS監査、シリアル接続と保守クライアントの準備 |
| [monitoring](modules/monitoring/) | ログ送信、監査BlobとそのPrivate Endpoint、アラート |
| [guest](guest/) | 管理VMで実行するスクリプトと証明書Jobイメージに入れるワーカー |

空のAzure環境に[第05章](../docs/setup/05-build-infra.md)で基盤を構築し、[第06章](../docs/setup/06-verify-infra.md)で結果を照合します。通知用の送信ドメインは[第07章](../docs/setup/07-notification-dns.md)で検証し、[第08章](../docs/setup/08-notification-delivery.md)で[通知用モジュール](modules/monitoring/notification-runtime.bicep)を個別配備します。送信用の専用サブネットと基本通信は第05章で構築し、専用ACSのホストを確認した後に第08章でそのHTTPS許可を追加します。この資材での構築を再開するときは、NSGカタログが対象とするサブネットの作成済みルールを読み取り、現行の定義と照合します。規則名・通信条件が一致しない場合は、基盤のネットワーク配備に進む前に停止します。

導入先固有の設定は[paramsの例とSchema](../params/)を基に、環境別の保護paramsに記入します。 [入力手順](../docs/setup/04-params.md)

GatewayのAPI・ポリシー・アプリ配備は [apps/api-gateway/deploy](../apps/api-gateway/deploy/)、Portal本体の配備は [apps/portal/deploy](../apps/portal/deploy/) にあります。
