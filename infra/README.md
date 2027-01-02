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
| [monitoring](modules/monitoring/) | ログ送信、監査BlobとそのPrivate Endpoint、アラート、調査用の共有ブック、[Grafana の親リソース](modules/monitoring/grafana/main.bicep) |
| [guest](guest/) | 管理VMで実行するスクリプトと証明書Jobイメージに入れるワーカー |

空のAzure環境に[第05章](../docs/setup/05-build-infra.md)で基盤を構築し、[第06章](../docs/setup/06-verify-infra.md)で結果を照合します。第05章で監視規則とAzure Monitorのアクショングループも作成します。[第07章](../docs/setup/07-notification-recipients.md)で宛先を照合し、[第08章](../docs/setup/08-notification-test.md)で受信を試験します。この資材での構築を再開するときは、NSGカタログが対象とするサブネットの作成済みルールを読み取り、現行の定義と照合します。規則名・通信条件が一致しない場合は、基盤のネットワーク配備に進む前に停止します。

導入先固有の設定は[paramsの例とSchema](../params/)を基に、環境別の保護paramsに記入します。 [入力手順](../docs/setup/04-params.md)

GatewayのAPI・ポリシー・アプリ配備は [apps/api-gateway/deploy](../apps/api-gateway/deploy/)、Portal本体の配備は [apps/portal/deploy](../apps/portal/deploy/) にあります。両アプリの配備後に[第17章](../docs/setup/17-deploy-dashboard.md)で Grafana の画面定義を反映します。基盤の再配備では画面定義を更新しません。

画面を修正するときは [grafana](modules/monitoring/grafana/) の `overview.json`（全体概要）、`canvas.json`（構成図）、`tabs/`（個別タブ）、`styles.json`（表示形式）、`logs/`（KQL）を編集します。[画面の生成処理](../scripts/deployment/helpers/dashboard_definition.py)が監視先の役割を各環境のリソースに対応付け、[容量の表示処理](../scripts/deployment/helpers/dashboard_capacity.py)がパネル番号に対応する説明と参考線を設定します。パネルの追加や番号変更時は、[合成環境での試験](../tests/audit/test_dashboard_definition.py)で表示先と参照先を確認します。
