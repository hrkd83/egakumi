# prod・stg・devの容量設計

[Gatewayの性能目標](../../testing/gateway-capacity.md)に沿った新規構築の標準値。App Gateway・APIM・Broker・Broker SQLの標準容量は公開paramsに記入してある。Foundryのモデルは全環境で新規配備に `GlobalStandard` を使い、個別配備の計画で確認したクォータ残量と配備可能量の範囲で容量を割り当てる。処理能力は本番相当のAzure経路で検証する。 [必須の容量設定と公開例](parameters.md#環境ごとに確定する容量) · [Foundryの容量とクォータ](capacity/foundry.md) · [本番の概算月額](production-running-cost.md)

## 環境ごとの役割

| 環境 | 利用者 | 機能と容量 | 受入 |
| --- | --- | --- | --- |
| `prod` | 本番利用を認可した利用者 | 全機能を有効化し、本番の処理量、同時接続、縮退時の容量を確保 | 通常ピーク500 RPS・同時SSE 12,000本を60分、ストレス1,000 RPS・同時SSE 24,000本を15分、平均60秒のSSEを混在させる試験、240秒超および15分のSSE |
| `stg` | ステージングの検証利用者 | 本番相当のアクセス制御・閉域接続を小規模な容量で運用。監査本文の保管・層移行・復元・保護期限後の削除を短い周期で検証 | 認証・検査・公開経路の機能受入。容量受入を行う場合は `prod` の容量とバックエンド条件に合わせる |
| `dev` | 指定した開発者・検証ID | 認証・API・ネットワーク制御・監査を開発向けの小規模な容量で運用。監査本文の層移行・復元を短い周期で検証 | 開発時の構築、API・モデル試用、保守・復旧手順の機能受入 |

## 公開例の初期配備値

| 対象 | `prod` | `stg` | `dev` |
| --- | --- | --- | --- |
| [App Gateway・WAF](capacity/application-gateway.md) | `WAF_v2`、Prevention、20〜30インスタンス | `WAF_v2`、Prevention、1〜2 | `WAF_v2`、Prevention、1〜2 |
| [App Gatewayの公開HTTP／HTTPS](../../operations/network-security-groups.md#appgwagw) | TCP 80・443、初期許可元 `0.0.0.0/0` | TCP 80・443、初期許可元 `0.0.0.0/0` | TCP 80・443、初期許可元 `0.0.0.0/0` |
| [Gateway・Portalの認証](../identity/gateway-authentication.md) | GatewayはEntra Bearer `Gateway.Invoke` と購読キー。PortalはEntra OIDC | GatewayはEntra Bearer `Gateway.Invoke` と購読キー。PortalはEntra OIDC | GatewayはEntra Bearer `Gateway.Invoke` と購読キー。PortalはEntra OIDC |
| [Firewall・Policy](capacity/firewall.md) | Premium、TLS検査、IDPS `Deny`、自動スケール | Premium、TLS検査、IDPS `Deny`、自動スケール | Premium、TLS検査、IDPS `Deny`、自動スケール |
| [APIM](capacity/apim.md) | Classic Premium、12ユニット（入力範囲2〜12）、内部VNet統合、自動ゾーン分散 | Classic Premium、1ユニット（入力範囲1〜12）、内部VNet統合、自動ゾーン方式 | Classic Developer、1ユニット固定、内部VNet統合、可用性ゾーン非対応 |
| [APIMの管理用Public IP](capacity/apim.md) | 専用Standard IPv4を1個 | 専用Standard IPv4を1個 | 専用Standard IPv4を1個 |
| [APIMの容量アラート](capacity/apim.md) | Capacity 80%超 | Capacity 80%超 | Capacityアラート対象外 |
| [Foundry・Document Intelligence](capacity/foundry.md) | language・audio・creative・workflowに12・5・5・6件、モデルごとの最小初期容量。`FormRecognizer` `S0` 1件 | language・audio・creative・workflowに12・5・5・6件、モデルごとの最小初期容量。`FormRecognizer` `S0` 1件 | language・audio・creative・workflowに12・5・5・6件、モデルごとの最小初期容量。`FormRecognizer` `S0` 1件 |
| [Credential Broker](capacity/container-apps.md) | 1 vCPU・2 GiB／レプリカ、5〜10レプリカ | 1 vCPU・2 GiB／レプリカ、1〜2レプリカ | 0.5 vCPU・1 GiB／レプリカ、1〜2レプリカ |
| [Portal](capacity/container-apps.md) | 0.5 vCPU・1 GiB／レプリカ、1〜2レプリカ | 0.5 vCPU・1 GiB／レプリカ、1〜2レプリカ | 0.5 vCPU・1 GiB／レプリカ、1〜2レプリカ |
| [本文監査中継](capacity/container-apps.md) | 2 vCPU・4 GiB／レプリカ、25〜50レプリカ | 1 vCPU・2 GiB／レプリカ、1〜2レプリカ | 1 vCPU・2 GiB／レプリカ、1〜2レプリカ |
| [Broker SQL](capacity/azure-sql.md) | `GP_Gen5_4`、4 vCore、32 GiB、ゾーン冗長は自動判定、Geo、PITR 35日 | `GP_Gen5_2`、2 vCore、32 GiB、ゾーン冗長は自動判定、Geo、PITR 35日 | `GP_Gen5_2`、2 vCore、32 GiB、ゾーン冗長は自動判定、Geo、PITR 35日 |
| [Portal認証SQL](capacity/azure-sql.md) | `GP_Gen5_2`、2 vCore、32 GiB、非ゾーン冗長、Geo、PITR 14日 | `GP_Gen5_2`、2 vCore、32 GiB、非ゾーン冗長、Geo、PITR 7日 | Basic 5 DTU、2 GiB、非ゾーン冗長、Geo、PITR 7日 |
| [Graph委任接続](capacity/credential-manager.md) | 12プール、1プールあたり8,000件の登録枠 | 12プール、1プールあたり8,000件の登録枠 | 12プール、1プールあたり8,000件の登録枠 |
| [Key Vault](capacity/key-vault.md) | Standard、4用途、削除保持90日、消去保護 | Standard、4用途、削除保持90日、消去保護 | Standard、4用途、削除保持90日、消去保護 |
| [ACR](capacity/acr.md) | Premium 1個、Private Endpoint、公開アクセス無効 | Premium 1個、Private Endpoint、公開アクセス無効 | Premium 1個、Private Endpoint、公開アクセス無効 |
| [標準監査ストレージ](capacity/storage.md) | StorageV2 `Standard_GRS` 2個、保持ポリシー `Locked` 2,557日 | StorageV2 `Standard_GRS` 2個、保持ポリシー `Unlocked` 21日 | StorageV2 `Standard_GRS` 2個、保持ポリシー `Unlocked` 21日 |
| [証明書Jobの状態Blob](capacity/storage.md) | `Standard_LRS` | `Standard_LRS` | `Standard_LRS` |
| [本文監査 Event Hubs](capacity/event-hubs.md) | Premium 6 PU、64パーティション、保持90日 | Premium 1 PU、16パーティション、保持7日 | Standard 1 TU、8パーティション、保持7日 |
| [Event Hubsの実行時監査ログ](capacity/event-hubs.md) | `RuntimeAuditLogs` を収集 | `RuntimeAuditLogs` を収集 | `RuntimeAuditLogs` は収集対象外 |
| [本文監査索引の再走査と削除](../audit/gateway-payload-audit-design.md) | 再走査97日、作成後2,557日超で削除対象 | 再走査14日、作成後21日超で削除対象 | 再走査14日、作成後21日超で削除対象 |
| [監査本文Blobの層移行](capacity/storage.md) | Hotで着信、作成後1日超でCold、最終更新後1,095日超かつ最終層変更後30日超でArchive | Hotで着信、作成後1日超でCold、最終更新後16日超かつ最終層変更後2日超でArchive | Hotで着信、作成後1日超でCold、最終更新後16日超かつ最終層変更後2日超でArchive |
| [Azure Monitor](capacity/azure-monitor.md) | Log Analytics `PerGB2018`、90日、日次上限なし。Application Insightsは100 GB/日、80 GBの警報。診断とData Export | Log Analytics `PerGB2018`、90日、日次上限なし。Application Insightsは100 GB/日、80 GBの警報。診断とData Export | Log Analytics `PerGB2018`、90日、日次上限なし。Application Insightsは100 GB/日、80 GBの警報。診断とData Export |
| [管理VM・ディスク](capacity/management-vm.md) | `Standard_D2s_v5` 1台（2 vCPU・8 GiB）、`StandardSSD_LRS` 128 GiB | `Standard_D2s_v5` 1台（2 vCPU・8 GiB）、`StandardSSD_LRS` 128 GiB | `Standard_D2s_v5` 1台（2 vCPU・8 GiB）、`StandardSSD_LRS` 128 GiB |
| 短命LinuxビルドVM | 作業時のみ `Standard_D2as_v6` | 同左 | 同左 |
| [ネットワークとDNS](capacity/network.md) | VNet、NSG、UDR、Standard Public IP、Private Endpoint、Private DNS、事前準備した公開Azure DNSゾーン | VNet、NSG、UDR、Standard Public IP、Private Endpoint、Private DNS、事前準備した公開Azure DNSゾーン | VNet、NSG、UDR、Standard Public IP、Private Endpoint、Private DNS、事前準備した公開Azure DNSゾーン |

保持期間は新規構築の初期値。`stg` と `dev` では、初回受入で層移行・復元・削除の試験を開始できる。撤去時は設定と実状態が一致する `Unlocked` ポリシーを解除する。 [短期ライフサイクルの受入](../../setup/14-verify-deployment.md#本文監査の短期ライフサイクル) · [Blobの保持ポリシー](https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-container-level-worm-policies)

## 環境の選択と公開入口

- `params/{prod,stg,dev}.example.json` と `infra/config/{prod,stg,dev}.json` を使う。準備コマンドで `--profile prod|stg|dev` を必須にし、サンプルと正本の組を選択する。`environmentName` は従来どおり最大4文字のリソース識別子とし、SKUは名前から推測しない。保護されたparamsの `configFile` は、選択した標準configを指す生成項目とする。初回、再開、個別配備、更新、撤去で同じプロファイルを使う。配備出力とチェックポイントにもプロファイルを記録し、操作前に照合する。
- paramsは導入先の容量、リージョン、VNet・サブネット、公開名、ID等の環境入力を持つ。paramsの容量は各公開例から引き継ぎ、必須値が欠落していれば設定検証で停止する。config で SKU・ゾーン・冗長化・保持・共通機能を管理し、Foundry のモデル候補は `apps/foundry/models.json` で管理する。Foundry モデルの新規配備では、`GlobalStandard` の最新 GA 版を Azure のカタログで確認する。3環境の公開DNS、Entraアプリ、マネージドID、秘密、運用状態を分ける。ハブに接続するVNetのアドレスは重複させない。
- App GatewayサブネットのHTTP/HTTPSの初期許可元は全プロファイルで `0.0.0.0/0`。環境の要件に応じて、構築後にAzureポータルで接続元を絞る。 [公開入口の制限](../../operations/network-security-groups.md#構築後に公開入口を絞る)
- 各環境のPortalサインインとGatewayのBearer認証には、それぞれの環境用のEntraアプリを使う。トークンの認証テナントと宛先を検証し、Gatewayでは `Gateway.Invoke` も確認する。購読キーは対象環境で必要な場合に発行する。ネットワーク制限、本人認証、RBACは別々に受入確認する。

## Azureでの受入順序

1. [新規構築手順](../../../README.md#新規クローンから構築する)で共用基盤を構築し、GatewayとPortalを個別に配備する。対象リージョンでSKU、ゾーン、容量枠を確認する。公開入口を絞った環境では、許可範囲の内外から接続を確認する。
2. 合成バックエンドで通常・ストレス負荷をかけ、RPS、同時SSE、99.9%以上の正常完了、15分のSSE、縮退時の余力を計測する。Foundry・認証・ツールは各サービスの実クォータと実測で確認する。 [負荷試験の判定基準](../../testing/gateway-capacity.md#azureでの受入目標)
3. 監査中継、[Event Hubs](capacity/event-hubs.md)、Capture、索引Jobを含む標準経路で同じ業務負荷をかける。第三者製品を接続した後は、検査の遅れと追いつく時間も測る。
