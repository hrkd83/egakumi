# 監査ログの設計

空のAzure環境から構築する資材の設計。ログの確認とAzure受入は[監査ログの確認](request-body-audit.md)を参照する。

Gatewayで取得する本文と、後日接続する第三者製品の非同期検査は、[本文監査の構成](gateway-payload-audit-design.md)を参照する。

## 標準構築の構成

App Gateway・Azure Firewall・APIM・Foundry・Document Intelligenceの標準診断を有効にする。Log Analyticsを共通の検索先とし、対象の監査ログを取り込み時からStorageへも保存する。Foundryエージェントの本文監査を使う場合は、閲覧を制限したワークスペースベースのApplication Insightsをプロジェクトへ接続する。

診断とアプリの観測にはAzure Monitor、Application Insights、Log Analytics、Data Export、監査Blobを使う。Gatewayの本文は専用のYARP中継とEvent Hubs Captureで同じプラットフォーム監査Storageへ保存する。APIMは標準のAzure Monitorロガーと既存の認証主体・判定のトレースを使う。モデルAPIはAPIMからFoundryへ直接ルーティングする。本文の保存が必須なAPIは、提供するメディア形式の採取範囲と、業務経路から監査Blobへの到達を公開前に確認する。

基盤用の監査Storageは基盤のリージョンに置く。Document IntelligenceとFoundryの `language`、`creative`、`audio`、`workflow` には、各収集元と同じリージョンに専用の監査Storageを置く。同じリージョンを選んだ場合も、継続中の標準診断の保管先はこの6用途で分け、StorageごとにBlob Private Endpointを用意する。 [診断設定の宛先要件](https://learn.microsoft.com/en-us/azure/azure-monitor/platform/diagnostic-settings#destinations)

| 用途 | 監査コレクターのキー | 配置先 |
| --- | --- | --- |
| 基盤の監査 | `collectPlatform` | `location` |
| Document Intelligenceの診断監査 | `collectDocumentIntelligence` | `documentIntelligenceLocation` |
| Foundry languageの診断監査 | `collectFoundry-language-<region>` | `foundryLocations.foundryLanguage` |
| Foundry creativeの診断監査 | `collectFoundry-creative-<region>` | `foundryLocations.foundryCreative` |
| Foundry audioの診断監査 | `collectFoundry-audio-<region>` | `foundryLocations.foundryAudio` |
| Foundry workflowの診断監査 | `collectFoundry-workflow-<region>` | `foundryLocations.foundryWorkflow` |

基盤用のStorage名は `st<compactStem>plat`。Document IntelligenceとFoundryの専用Storageは `st<compactStem><roleCode><regionHash>` とする。`compactStem` は環境名と製品名をつないでハイフンを除いた値を使う。`roleCode` は Document Intelligence が `d`、language が `l`、creative が `c`、audio が `a`、workflow が `w`。`regionHash` は収集元のリージョン識別子のSHA-256を16進数で表したときの先頭5文字を使う。Blob Private Endpointの名前は Document Intelligence が `pep-<stem>-audit-document-intelligence-blob`、Foundryが `pep-<stem>-audit-foundry-<role>-<regionHash>-blob`。用途とリージョンが同じ構築を繰り返すと同じStorage名を使う。 [Storageアカウントの命名規則](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/resource-name-rules#microsoftstorage)

Foundryの配置先を変更した場合は、対象用途の新しいリージョンの保管先へ新規ログを送る。Document Intelligenceの新規ログも専用Storageへ送る。従来の共有Storage（`st<compactStem>fndry`）や以前のリージョンにある記録は、各保管先で設定済みの保持条件に従って保全する。

証明書ジョブの状態Storageは、排他リースと実行結果を保持する。Blobサービスへの操作ログは基盤の監査Storageへ送る。 [Blob Private EndpointへのNSGルール](../../operations/network-security-groups.md)

| 記録元 | 収集する分類と監査項目 | 本番の長期保管 |
| --- | --- | --- |
| App Gateway | `ApplicationGatewayAccessLog` と `ApplicationGatewayFirewallLog`。接続元、HTTPメソッドとパス、応答状態、接続先と時間、WAFのルールと判定 | `AGWAccessLogs` と `AGWFirewallLogs` をData Export。ワークスペースの取り込み変換でURLクエリとWAFの生の一致値を除去してから保存する |
| Azure Firewall | `AZFWNetworkRule`、`AZFWApplicationRule`、`AZFWIdpsSignature`、`AZFWThreatIntel`。許可・拒否、適用ルール、通信元・宛先、FQDN、TLS検査フラグ、IDPS署名と判定。DNSプロキシの `AZFWDnsQuery` と内部FQDN解決失敗の `AZFWFqdnResolveFailure` も対象 | Network RuleとIDPSは診断設定から並行保存。Application RuleとThreat Intelligenceは `TargetUrl` 除去後にData Export。DNS診断は90日検索用。DNATは使用時に追加 |
| APIM | `GatewayLogs`、`GatewayLlmLogs`、`WebSocketConnectionLogs`。要求ID、認証主体・方式、API・操作、認可／制限の結果、接続先、HTTP結果、時間、モデル使用量、WebSocketの接続と終了 | `ApiManagementGatewayLogs` と `ApiManagementGatewayLlmLog` をData Export。本文を採らず、URLのクエリや資格情報を除外。WebSocket接続ログは診断設定から並行保存し、宛先・エラー欄への資格情報混入を受入で確認 |
| Foundryアカウント | `Audit`、`RequestResponse`、`AzureOpenAIRequestUsage`。管理・アクセスの監査、推論の結果と時間、使用量。モデルAPIの生のプロンプトと応答は本文監査の対象として保証しない | `AzureDiagnostics` からのData Exportは非対応。アカウントの診断設定から同じ用途・リージョンの専用Blobへ並行保存 |
| Document Intelligence専用リソース | `core-audit` の `Audit` と `core-metrics` の `AllMetrics` | `Audit` は専用リソースの診断設定から `documentIntelligenceLocation` の監査Blobへ並行保存。メトリクスはLog Analyticsで確認 |
| Foundryプロジェクト | プロジェクトの `Audit`。エージェントのプロンプト・モデル入出力・関連スパンはApplication Insights経由。プロジェクトの診断カテゴリ `Trace` は利用可否と内容を確認し、運用に必要な場合に検索先へ追加 | プロジェクトの `Audit` は親アカウントと同じ専用Blobへ並行保存。エージェント本文は `AppGenAIContent`、照合に必要な `AppDependencies`、`AppRequests`、`AppTraces` などはData Exportで保存 |

[App GatewayとWAFのログ](https://learn.microsoft.com/en-us/azure/application-gateway/monitor-application-gateway-reference) · [WAFログテーブル](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/tables/agwfirewalllogs) · [Firewallのログ分類](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-logs/microsoft-network-azurefirewalls-logs) · [APIMの標準ログ](https://learn.microsoft.com/en-us/azure/api-management/monitor-api-management) · [Foundryアカウントの診断](https://learn.microsoft.com/en-us/azure/foundry/how-to/diagnostic-logging) · [Foundryプロジェクトの診断分類](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-logs/microsoft-cognitiveservices-accounts-projects-logs)

### Foundryの本文を取得できる範囲

| 経路 | 標準機能で取得する範囲 |
| --- | --- |
| Foundryでホストするエージェント | Connected resourcesのApplication Insights接続を通して、サーバー側トレースのプロンプトとモデル入出力を採る。初期のモデル配備とは別に、エージェントを使う段階で有効化と着信を確認する |
| Chat Completions・Responses・Claude Messagesなどの直接REST | APIMのメタデータとFoundryの推論診断。プロンプト・生成結果・SSEの本文は、対象形式を監査中継で別途採取する |
| 埋め込み、画像／音声、Graph、PII、Document、MCP | 各サービスとAPIMが出す診断・要求メタデータ。対象のテキスト本文は監査中継で採取し、バイナリ実体は保存対象外とする |
| Responses WebSocket | 監査中継で要求と応答の本文を複製し、[接続と推論単位で照合](gateway-payload-audit-design.md)する |
| 音声の WebSocket・WebRTC | 基盤は接続・制御操作の結果を記録する。セッション内の業務テキストや文字起こしは、必要に応じて呼び出し側で記録する |

基盤資材はFoundryプロジェクトのマネージドIDへ `Monitoring Metrics Publisher` を付与する。Application Insightsへの接続は、保護テーブルまたは専用ワークスペースで本文の閲覧権限を制限してから行う。合成プロンプトで `AppGenAIContent` への着信、通常の監視担当者からの閲覧拒否、他のテーブルに本文が複製されないことを確認する。生成AIの本文テーブルはワークスペースDCRで変換できないため、認証情報をエージェントの入力やツール引数へ渡さないようにする。 [本文監査の有効化手順](../../operations/foundry-agent-audit.md) · [AppGenAIContentの仕様](https://learn.microsoft.com/azure/azure-monitor/reference/tables/appgenaicontent)

### ログの照合

- App Gatewayは `TransactionId` とAPIM側の `x-appgw-trace-id` で照合する。入口で遮断された要求はApp Gatewayの記録で調べる。
- APIMの要求IDを `x-ms-client-request-id` で下流へ引き継ぐ。Foundry側で使える要求ID、Trace ID、Span IDを調査クエリに含める。エージェントの本文とスパンはTrace ID／Span IDで照合する。バックエンドの診断やエージェントトレースに照合キーが出なければ、未照合として表示する。
- Firewallは通信が通過した区間を、時刻、通信元・宛先、ポート、FQDNで関連付ける。接続再利用やNATで候補が複数なら候補として扱う。APIMからPrivate Endpointへ直接流れる区間は、APIMと接続先の記録で確認する。

[現行の要求IDの照合](audit-identification.md) · [APIMから下流への要求ID](../../../apps/api-gateway/policies/fragments/request/core-api-request-preparation/core-api-request-preparation.xml#L10)

## 構築リソースの診断一覧

配備するすべてのリソースを対象に、下表のいずれかへ分類する。列挙した監査分類を各リソースの診断設定で有効にする。ゲストログとApplication Insightsは固有の収集経路を使う。メトリクスやトラブルシューティング用のログは、日常監視に必要なものだけをLog Analyticsへ送り、監査Blobに保管する対象は下表で明示する。

| 配備 | リソースとスコープ | Log Analyticsで取得するもの | 本番の7年保管 |
| --- | --- | --- | --- |
| 基盤 | App Gateway、Firewall、APIMサービス、Foundryアカウントとプロジェクト、Document Intelligence | 上表。診断設定は各親リソースに付ける。APIM各APIの診断は記録項目を決める既存設定を使う | 上表 |
| 基盤 | サブスクリプション | Activity Logの管理、セキュリティ、ポリシー、構成変更、正常性。独自のログを出さないリソースのARM操作もここで確認 | 診断設定から並行保存 |
| 基盤 | 業務用・APIM専用・公開TLS用Key Vault | `AuditEvent`。認証主体、鍵・秘密への操作、結果 | 診断設定から並行保存 |
| 基盤 | Firewall CA のルート・中間用 Key Vault | `AuditEvent`。認証主体、鍵・証明書への操作、結果 | この環境の Log Analytics だけに転送 |
| 基盤 | ACR | `ContainerRegistryLoginEvents` と `ContainerRegistryRepositoryEvents`。ログイン、イメージのpush・pull・削除 | 診断設定から並行保存 |
| 基盤 | 所有する各NSG | `NetworkSecurityGroupEvent` と `NetworkSecurityGroupRuleCounter`。ルール評価とカウンターの記録 | 診断設定から並行保存。Firewall CA ワーカー用 NSG はこの環境の Log Analytics だけに転送 |
| 基盤 | VNet、Public IP | 対象機能が発行する `VMProtectionAlerts` やDDoS通知等を、カテゴリと機能の有効状態を確認して登録。通常の通信判定はFirewall／NSGで確認 | 有効にしたセキュリティ通知を並行保存 |
| 基盤 | Windows 管理VM | Windows 用 Azure Monitor Agent と DCR で、ログオン・ログオフ、RDP、Windows Update の指定イベントを `Event`、性能を `Perf` に収集。VM・NIC・ディスクの構成変更は Activity Log | `Event` を Data Export で基盤監査の Blob へ送り、`am-event` コンテナーに長期保持。性能の `Perf` は Workspace で保持。 [Log Analytics Data Export](https://learn.microsoft.com/azure/azure-monitor/logs/logs-data-export) |
| 基盤 | 監査用Storageと証明書の状態保存StorageのBlobサービス | `StorageRead`、`StorageWrite`、`StorageDelete`。アクセス主体、操作、成否。アクセスURLに資格情報がないことを確認 | 監査Storage自身のアクセスログはLog Analyticsで90日。監査Blobへの書き込みを同じ保管先へ記録すると循環するため、`StorageBlobLogs` 全体のData Exportは設定しない。証明書の状態保存Blobは監査Storageへ並行保存 |
| 基盤 | Log Analytics、Application Insights、DCR・アラート | ワークスペースの `Audit` と、接続済みApplication Insightsの `App*`。Data Exportの正常性・失敗・設定変更を監視 | ワークスペースの検索監査はKQL本文を取り込み時に除いてData Export。監査に使うアプリテレメトリーもData Export |
| 基盤／Gateway／Portal | Portal・Credential Broker・証明書JobのACA環境と配備するアプリ・Job | 環境でコンソールとシステムログを一度だけ収集。リビジョン、Job成否、再起動。IngressのHTTP診断は既存ログで追えない運用上の用途がある場合に追加 | ACAコンソールとシステムログは90日。証明書への操作はKey Vaultと証明書状態Blobの監査で長期保管 |
| 基盤／Gateway／Portal | 基盤の共有SQL論理サーバー、GatewayのBroker DB、PortalのDB | 共有サーバー側でSQL監査を有効にし、`SQLSecurityAuditEvents` で認証と権限・DB主体の変更を収集。二つのDBの記録を確認する。EntraがSQL到達前に拒否した認証は、Entraテナント側のサインインログで確認する。SQL本文を一括採取する既定のバッチ分類は対象から外す | `AzureDiagnostics` に入るため同リージョンのBlobへ標準の並行保存。SQL監査ポリシーから直接Blobへ書く場合は、SQL側の保持日数をWORM期間より長く設定し、保護付き追記を確認する |
| 基盤／Gateway／Portal | APIM内部のAPI／ポリシー／Product／Credential Manager、Foundryモデル配備、Key Vault子リソース | 親サービスの診断やActivity Logで操作を確認する | 親の監査経路に従う |
| 基盤／Gateway／Portal | リソースグループ、マネージドID、RBAC、サブネット、UDR、Firewall／WAFポリシー、Private Endpoint、DNSゾーン／レコード／リンク、各構成用子リソース | 変更はActivity Log。通信・データアクセスはApp Gateway、Firewall、NSG、接続先サービスを使う。参照する公開DNSゾーンの変更は管理サブスクリプションのActivity Logで確認する。ACAが管理する内部ロードバランサーはACA環境の診断で追う | サブスクリプションの監査経路に従う |

[Azureのリソース種別ごとのログ一覧](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/logs-index) · [ACR](https://learn.microsoft.com/en-us/azure/container-registry/monitor-container-registry-reference#resource-logs) · [NSG](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/supported-logs/microsoft-network-networksecuritygroups-logs) · [ACA環境](https://learn.microsoft.com/en-us/azure/azure-monitor/reference/tables/microsoft-app_managedenvironments) · [Azure SQL監査](https://learn.microsoft.com/en-us/azure/sql-database/sql-database-auditing-get-started) · [Blob診断の出力先制約](https://learn.microsoft.com/en-us/azure/storage/blobs/monitor-blob-storage#destination-limitations)

## 保持と運用

- **Log Analyticsは3環境とも90日**。対象テーブルはAnalyticsプランとし、テーブル個別の保持が上書きされていないことを読み戻す。監査BlobはGRSと保護付き追記を使い、保持ポリシーは `prod` が `Locked` 2,557日、`stg` と `dev` が `Unlocked` 21日。保管対象は取り込み時からBlobにも保存する。本番ではLog Analyticsの保持期間を過ぎた記録をBlobの保護期間内に調べられる。 [Log Analyticsの設定](../../../infra/config/capacity/azure-monitor.json) · [監査Storageの設定](../../../infra/config/capacity/storage.json)
- **保管経路は監査分類ごとに一つ**。変換が必要な表とApplication Insights経由の表はData Export。標準診断から並行保管する場合は発生元と同リージョン、Data Exportはワークスペースと同リージョンのStorageを使う。既存の信頼済みサービス例外でAzure Monitorの書き込みを認め、読み取りはPrivate EndpointとRBACで担当者に限定する。
- **Foundry本文の7年保管は現物で受入**。`AppGenAIContent` は既存のエクスポート設定に含まれていない。エージェントを追加するときに合成用のトレースでテーブルを確認し、90日の保持とData Exportを設定してから利用者に公開する。設定の作成結果に加え、保護付き設定のまま合成の入力・出力が `am-*` のBlobに届くことを確認する。標準の継続配送が成立しない場合は、本文の長期保管を未対応と記録し、別の実装判断にする。
- **配送エラーを監視する**。Data Exportは最大12時間再試行し、重複・未達が起こり得る。標準の失敗メトリクスとテーブルの最終着信時刻を確認し、障害時は90日以内にAzure Monitorのクエリから対象期間の記録を抽出してWORMへ補完する。標準構築に常駐保存ワーカーや定期移送Jobは追加しない。

[Log Analyticsの保持期間](https://learn.microsoft.com/en-us/azure/azure-monitor/logs/data-retention-configure) · [診断設定の宛先要件](https://learn.microsoft.com/en-us/azure/azure-monitor/data-collection/diagnostic-settings#destinations) · [Data Exportの制約と配送監視](https://learn.microsoft.com/en-us/azure/azure-monitor/logs/logs-data-export) · [Blobの不変ポリシー](https://learn.microsoft.com/en-us/azure/storage/blobs/immutable-policy-configure-container-scope)

## 資材と配備後の確認

1. **基盤の診断設定を完成させる。** 診断設定の中央定義と各リソースのBicepで上表の分類を追加する。Gateway・Portalで後から作る対象は各配備モジュールから設定し、構築の配備段階と診断の所有者を揃える。管理VMのゲストログはDCR、Foundryのエージェント本文監査は受入を伴うApplication Insights接続で扱う。各配備の受入時に `az monitor diagnostic-settings categories list` と診断設定の読み戻しで、対応分類、送信先、対象外の理由を確認する。Activity Logのみで扱うものにも配備一覧で理由を残す。 [診断設定の中央定義](../../../scripts/deployment/helpers/diagnostics.py) · [本文監査の有効化手順](../../operations/foundry-agent-audit.md)
2. **既存の保管基盤を使う。** [監視モジュール](../../../infra/modules/monitoring/monitoring.bicep#L49)の保持テーブル・Data Exportと、同リージョンのBlobコンテナー定義を更新する。取り込み変換は[既存の変換定義](../../../infra/modules/monitoring/log-privacy.json)に追加し、[基盤のDCR検証](../../../scripts/deployment/helpers/log_privacy.py)も同時に揃える。新規コンテナーは配備のロック・再実行・撤去判定にも追加する。WAF、APIMのGateway／LLMログ、ワークスペースのクエリ監査は変換後のレコードへ切り替え、未変換のBlob直送を止める。APIMの `core-audit` 設定にはWebSocketの並行保存を残す。既存のAPIM `gateway-request` トレースは `ApiManagementGatewayLogs.TraceRecords` とともに保全する。 [既存のAPIM監査クエリ](../../../scripts/audit/audit-usage.kql#L10)
3. **Gatewayを標準の転送経路に戻す。** Chat Completions、Responses、対象の画像生成は APIM 後段の PII 専用中継から Foundry Private Endpoint を使う。Claudeの手動配備ひな型もFoundry直結にする。認証・認可、既存のモデル指定、応答本文とSSEの逐次配信を回帰確認する。DocumentやPIIの公開API契約を作る処理からは監査提出部分だけを外す。 [OpenAIの定義](../../../apps/api-gateway/apis/openai-inference-v1.json) · [APIMの配備テンプレート](../../../apps/api-gateway/api-publication.bicep) · [Claudeの手動追加](../../../apps/api-gateway/policies/portal-examples/claude-messages.md)
4. **空の環境からの受入を行う。** ローカルでは各段階のBicepコンパイル、診断設定・出力先の整合、再実行、API／SSEの回帰を確認する。Azureでは、WAF遮断、Firewallの許可・拒否とTLS検査、APIMの認証・制限、Foundryの推論診断、エージェントの合成プロンプトと応答を発生させる。Log AnalyticsとBlobの実着信、要求の照合、秘密値の除外、権限の拒否、対象プロファイルの保持ポリシー、配送欠落の復旧を確認する。
