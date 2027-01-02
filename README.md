# egakumi

> **WIP / Work in Progress（開発中）**
>
> 本リポジトリは、設計・実装・検証を継続している開発中のプロジェクトです。仕様・API・構成・導入手順には未完成・未検証の部分があり、互換性を保たない変更を行う場合があります。公開資料や勉強会動画の存在は、本番利用に向けた検証の完了を意味しません。本番利用前に、導入先でセキュリティ・権限・動作・構築／撤去・費用を評価・検証してください。

egakumiは、AIを企業・組織の「働き手」として迎え、既存の業務環境・権限・運用につなぐための構想と共通基盤です。人がAIに相談する体験から、AIが働きかけるバディ、専門AIチームへの業務委託へと発展する体験を目指します。

このモノレポには、企業でAIを利用するための接続、APIの保護と認証、利用制限、監視・監査をAzure上で構築・運用する資材をまとめています。

[勉強会動画](docs/videos.md) · [初回構築の手順](#新規クローンから構築する) · [Apache 2.0](LICENSE) · [素材・商標の扱い](MEDIA-LICENSES.md)

変更に着手する前に、[リポジトリ共通ルール（AGENTS.md）](AGENTS.md)と[開発ルール](DEVELOPMENT.md)を確認してください。**企業・実環境固有の情報は、Git管理する資材・公開文書・画像・ログ・コミット履歴へ含めません。** 資材はこの1つのcheckoutを正本として使い、実設定・秘密・記録はルートの`.local/<environment>/`、azd専用情報は`.azure/`へ保護保存します。この2領域はGit・公開用の配布物へ含めません。

## egakumiの構成

Application Gateway・Azure Firewall・API Management・Private Endpointを使い、AIモデル・テキストPII・文書解析とCMによる本人OAuth接続の正式APIを公開するAzure基盤です。BicepとAzure Developer CLIで構築・撤去し、外部サービス向けの汎用protocol中継も備えます。

初回構築は、共用基盤、Entraアプリ登録とAPIMの本人接続の準備、Foundryモデル、Gateway、Portal、監視ダッシュボードの順に進みます。個別配備は対象ごとに更新・再試行できます。

APIM名は`apim-<environment>-<product>-<apimInstanceId>`です。公開例の`<AUTO_GENERATED_APIM_INSTANCE_ID>`は初回自動生成のマーカーです。第01章の準備コマンドが6文字の英小文字・数字へ置換してローカルparamsへ保存します。基盤構築後、[第12章](docs/setup/12-entra-graph.md)でこの値から得たEntraのCM戻り先を実際のAPIM名と照合します。構築・更新・途中再開では識別子を保持し、撤去後の新規構築は[新しいAPIM識別子の準備](docs/operations/teardown.md#撤去後に新しく構築する)から進めます。

共通基盤の構築資材は[infra/](infra/README.md)、証明書Jobと管理VMで実行するスクリプトは[infra/guest/](infra/guest/)にあります。[apps/api-gateway/](apps/api-gateway/README.md)にAPI定義、APIMポリシー、WAFポリシーの設定、Gatewayの配備資材をまとめています。認証窓口のアプリとSQLは[apps/credential-broker/](apps/credential-broker/README.md)にあります。

業務APIの入口は、購読キーを提示した場合はAPIM購読キー、キーなしのBearer要求はEntraユーザートークンにより認可します。不正なキーをBearerで救済しません。Microsoft Graphは、Bearer接続では本人のOBO、例外キー接続では[Credential Managerの本人接続](docs/reference/identity/credential-manager-login.md)を使います。公開APIと配備モデルの正本は [API定義](apps/api-gateway/apis/)と参照configです。[Gatewayの認証と購読キー](docs/reference/identity/gateway-authentication.md)を参照してください。

HTTP・WebSocket・MCP・Realtime・CMを含む業務APIへ、同じURLのEntra Bearer認可を追加する公開資材を実装しています。対象はAPI正本・生成MCP・設定済みCM保護入口から自動生成し、ブラウザーの一時取引認証は専用経路に保持します。この全API対応の変更はAzureへ再配備しておらず、実接続の受入は対象環境ごとに確認します。 [Gatewayの認証契約](docs/reference/identity/gateway-authentication.md)

PortalはEntraサインインと本人のBearerによるAPI試用を提供します。標準の接続方式はOAuth（`Gateway.Invoke`）です。初期構築で利用者向け購読キーは発行しません。必要な場合だけ管理者がAzureポータルのAPIMで製品 `Released APIs` の購読を作成します。[購読キーの運用](docs/operations/access-and-keys.md)

## 新規クローンから構築する

**初期構築の第01〜18章は、同じローカルPCで進めます。** 一つのチェックアウトで `params.local.json` と `state/` を更新します。管理VMへの本人接続など、実際の経路を確かめる試験は対象の端末で行います。

第05章の `azd up` は独立したVNetに共用基盤とPrivate Endpoint、維持管理資料専用のAzure Blob Storageを作ります。このリポジトリでは `azd provision` と同じ処理です。作業PCからの[構築用の一時アクセス](docs/operations/construction-access.md)は基盤の配備後に必要なサービスだけに許可します。`params.local.json` の [`constructionAccess.sourceIps`](docs/operations/construction-access.md#source-ips) に複数の公開IPv4やCIDRを指定すると、選択したサービスだけに共通の一覧を適用します。省略時はSQLとHTTPSの送信元を別々に自動検出します。

日次点検には Azure Monitor 組み込みの Grafana を使います。第05章でダッシュボードの枠を用意し、第17章で配備先の構成に合わせて画面を設定します。再度 `azd up` を実行しても、既存の画面定義は維持します。

第18章の冒頭で[維持管理資料を保管](docs/operations/maintenance-records.md)し、一時アクセスを終了します。運用時は管理VMで最新版を取得し、更新後に新しい世代として保存します。構築用の送信元を指定したまま再配備しても、一時アクセスは再開されません。

| 順番 | 手順 | この段階で行うこと |
| --- | --- | --- |
| 01 | [事前準備](docs/setup/01-prerequisites.md) | 端末・Azure権限・命名・IP計画を確認し、paramsのひな型とAPIM識別子を用意 |
| 02 | [公開DNSの準備](docs/setup/02-public-dns.md) | 公開ゾーンとACME検証専用ゾーンを用意し、NS委任とチャレンジ用CNAME 2件を確認 |
| 03 | [DNS用マネージドIDの準備](docs/setup/03-dns-identity.md) | 証明書用IDに検証専用ゾーンのTXT操作権限を付与 |
| 04 | [基盤用paramsの準備](docs/setup/04-params.md) | 導入先のID・公開名・IP、DNS情報、SQL管理者グループ、容量を記入。PII 専用の `/26` を確保し、Responses WebSocket の利用有無を設定 |
| 05 | [基盤を構築](docs/setup/05-build-infra.md) | `azd up` で共用基盤を構築し、作業PCから必要な接続だけを一時許可 |
| 06 | [構築結果を確認](docs/setup/06-verify-infra.md) | 配備記録・診断設定・管理経路・一時権限の回収を照合し、失敗時は状態を確認して再開 |
| 07 | [監視の通知先を確認](docs/setup/07-notification-recipients.md) | Azure Monitorのアクショングループと受信者を照合し、必要なメールアドレスの確認を完了 |
| 08 | [標準メールの受信を試験](docs/setup/08-notification-test.md) | 承認済みの宛先にアクショングループのテスト通知を送り、受信結果を記録 |
| 09 | [egakumi-apiを登録](docs/setup/09-entra-api.md) | `Gateway.Invoke`、v2トークン、Graph委任権限の管理者同意、OBO用資格情報を設定 |
| 10 | [egakumi-credentialを登録](docs/setup/10-entra-credential.md) | 本人確認用のWeb戻り先、OIDCの管理者同意、フェデレーション資格情報を設定 |
| 11 | [egakumi-portalを新規登録](docs/setup/11-entra-portal.md) | Portal専用アプリにフェデレーション資格情報・リダイレクトURI・委任権限を設定し、paramsにClient IDを追記 |
| 12 | [Graph用アプリとAPIMの本人接続を準備](docs/setup/12-entra-graph.md) | Graph用のEntraアプリを登録し、APIMのCMプロバイダーを作成。Entraにフェデレーション資格情報を登録し、4アプリを照合 |
| 13 | [ローカルPCでアプリ配備を準備する](docs/setup/13-prepare-management-vm.md) | 同じ環境の入力と記録、配備ツール、DBA本人の両DBへの接続を確認 |
| 14 | [Foundryモデルを個別配備する](docs/setup/14-deploy-foundry.md) | モデルを計画・配備し、GatewayとPortalが参照する配備記録を確認 |
| 15 | [Gatewayを個別配備する](docs/setup/15-deploy-gateway.md) | [PII 専用中継](docs/setup/15-deploy-gateway.md#pii-relay)を配備し、稼働と APIM の接続設定を確認。`deploy_gateway.py` で Broker、CM 接続、APIM の API とポリシーを配備。REST の確認後、必要に応じて Responses WebSocket を開通 |
| 16 | [Portalを個別配備する](docs/setup/16-deploy-portal.md) | `deploy_portal.py` でPortal用DBのスキーマを適用し、Portal本体で初期サンプルを置き換え。WebSocket の実経路を確認済みの場合は [Responses の一覧を同期](docs/setup/15-deploy-gateway.md#responses-catalog) |
| 17 | [監視ダッシュボードを個別配備する](docs/setup/17-deploy-dashboard.md) | `deploy_dashboard.py` で対象環境の構成を照合し、Grafana の全体概要とリソース別のタブを配備 |
| 18 | [初回構築を受け入れる](docs/setup/18-verify-deployment.md) | [構築記録の保管と一時許可の終了](docs/setup/18-verify-deployment.md#finalize-construction)を実施し、管理VMでの復元、非公開経路と公開DNS・TLS、Gateway・Portalの動作と監視を確認 |

環境別の公開paramsには容量の標準値を記入しています。準備コマンドで作成した保護paramsで全項目を確認し、必要な容量を設定します。SKU・ゾーン・冗長化は標準configで管理します。 [容量の入力項目](docs/reference/configuration/parameters.md#環境ごとに確定する容量) · [configリファレンス](docs/reference/configuration/config-options.md)

**PII 専用中継は全環境で必須です。** HTTP/SSE だけを使う場合も、第05章の `azd up` で専用の内部環境を作ります。第15章で専用鍵・アプリ・APIM の接続先を順に用意し、Gateway を 1 回配備します。

**Responses WebSocket は任意です。** 利用する場合は[第04章](docs/setup/04-params.md#responses-websocket-preparation)で設定し、第05章の初回 `azd up` で監査中継の転送を準備します。第15章で REST の動作を確認してから WebSocket を開通します。

基盤構築の完了からPortal本体の配備までは、App GatewayでPortalバックエンドが異常表示でも進めます。Portalの `/api/health` が HTTP 200 を返すことは、第16章の配備後に確認します。

Azure基盤・Entraアプリ登録・利用者認証には、同じ `tenantId` を使います。基盤の監査ログはAzure Monitorへ集約します。 [テナントの設定](docs/setup/04-params.md#azureとentraのテナント指定)

構築・配備には、同じ環境の保護paramsとstateを使います。途中で停止した場合は、作成済みの基盤と記録を保持し、失敗した工程を再実行します。GitHub Actionsや管理端末上のDockerは標準手順の前提に含まれません。 [更新・再試行の手順](docs/operations/deployment.md#同じ環境を更新する)

撤去時は、同じparamsとazd環境で `azd down` を実行します。 [撤去の範囲・順序・再実行](docs/operations/teardown.md#撤去する)

## 作成される構成

| 用途 | 通信経路・配置 |
| --- | --- |
| APIのHTTPS入口 | 利用端末またはPortalサーバー → AppGW:443 → Firewall → 監査中継 → Internal APIM → Foundry・Document IntelligenceのPE／登録済みbackend。Responses、Chat Completions、対象の画像生成はマスキングの有無にかかわらず APIM → PII 専用中継 → Foundry |
| PortalのHTTPS入口 | 利用端末 → AppGW:443 → 基盤内Portal。API実行はPortalサーバーがGatewayを呼び出す |
| 汎用外部中継（個別連携時） | APIM → 許可した外向き経路 → 外部REST／MCP／A2A。サンプル入口はGatewayの標準APIに含めない |
| Responses WebSocket（採用時） | AppGW → Firewall → 監査中継 → APIM → PII 専用中継 → Foundry |
| WebSocket音声 | AppGW → Firewall → 監査中継 → APIM → 音声サービス。音声の本文は監査対象外 |
| WebRTC音声 | 接続準備・制御はGateway。音声本体は端末とAzureの間 |
| 運用 | Windows管理VM、作業時のみ作成するLinuxビルドVM、Key Vault、Log Analytics／Application Insights、監査Storage |

gRPCは基盤の提供要件から廃止しました。専用TCP入口と新規gRPC APIは作成せず、以前の設備・生成元は所有照合と撤去に限って扱います。

| 作成するRG名の形式 | 用途 |
| --- | --- |
| `rg-<environment>-<product>-id` | 基盤、アプリ、監査が使うユーザー割り当てマネージドID |
| `rg-<environment>-<product>-nw` | VNet、NSG、ルート、Firewall、AppGW、PE、Private DNS |
| `rg-<environment>-<product>-monitor` | 監視規則、通知用アクショングループ、Grafana ダッシュボード、共有ブック、監査ログの保存・索引と索引用の実行環境 |
| `rg-<environment>-<product>-svc` | APIM、Foundry・Project・モデル、Document Intelligence、Key Vault、共用SQL、Gateway・Portal・監査中継、証明書処理、ACR |
| `rg-<environment>-<product>-maint` | Windows管理VM、維持管理資料専用のStorage、保守と非公開ACR向けの一時ビルド環境 |

RG、マネージドID、Portal用とBroker用のDBは`azd up`が作成します。[管理ポータル](docs/setup/16-deploy-portal.md)用のACA環境・初期CA・非公開ACRと、`portal.<domain>`のApp Gateway入口も共通基盤に含みます。PortalのSQL初期化・本体・ヘルス監視・WAF調整は`deploy_portal.py`、BrokerのSQL初期化・本体・CM接続の権限・API公開は`deploy_gateway.py`が担当します。Gateway の HTTP、SSE、WebSocket は、Firewall の後ろにある監査中継から APIM に届きます。 [Gatewayの本文監査](docs/reference/audit/gateway-payload-audit-design.md)

[標準APIの一覧](docs/reference/gateway/api-contracts.md)で公開経路と操作を確認できます。[配備用JSON](apps/api-gateway/apis/)は1 API 1ファイルで管理します。

## 費用を確認する

費用は、基盤の稼働、Portal・Brokerの実行と保存、モデル・APIの利用、通信・監視・監査の合計で確認します。対象リージョン、SKU、台数、保持期間は導入先paramsと参照configから確定します。APIを呼ばなくても、稼働・保存に伴う費用があります。

| 費用の対象 | 現行構成で確認するもの |
| --- | --- |
| ネットワーク・入口 | Application Gateway、Firewall、Public IP、Private Endpoint、Private DNS、通信処理・転送量 |
| API・AI | APIM、Foundryのモデル・PII・音声、Document Intelligenceの文書解析などの利用量 |
| Portal・Broker | Portal用とBroker用のContainer Apps環境、各アプリのレプリカとCPU・メモリー、SQL初期化・定期ジョブ、非公開ACRとイメージ保存 |
| 監査 | 各サービスの診断設定、Log Analyticsの90日保持、本番監査Storageの約7年WORM、Foundry本文トレースの受入手順 |
| 永続化・運用 | 共用SQLサーバー内のPortal／credentials DB、管理VMとディスク、Key Vault、LAW／App Insights、ログexport、監査Storageと保持・複製、アラート・通知 |
| 基盤外の共有資源 | 公開DNS・ドメイン、企業ハブ・ExpressRoute／VPN・中央DNS等、採用する共有資源 |

App Gateway・APIM・Broker・Broker SQLの容量は、[prod](params/prod.example.json)・[stg](params/stg.example.json)・[dev](params/dev.example.json)の公開paramsに標準値を記入しています。Foundryモデルは、対象サブスクリプションのクォータ残量と Azure の配備可能量を個別配備時に照合して容量を決めます。 [モデル設定](apps/foundry/models.json) · [SKU・保護設定](infra/config/) · [Foundryの容量とクォータ](docs/reference/configuration/capacity/foundry.md)

[本番の概算月額](docs/reference/configuration/production-running-cost.md)を基に、導入・変更時には対象リージョンの単価と利用量で見積もり、稼働後は対象Subscriptionの利用額と照合します。撤去後も保護・保持により残るデータや共有資源の費用を確認します。

## 構築後に使う資料

- [配備の更新と再開](docs/operations/deployment.md)・[撤去と再構築](docs/operations/teardown.md)：対象環境を照合し、保持対象と残す証跡を確認します。
- [通常運用・改修の手順](docs/operations/README.md)・[運用テスト](docs/testing/operations-tests.md)：アプリ・API・モデル、secret・証明書、利用資格・監視などの通常保守を確認します。
- [API・認証・モデル・音声・証明書の仕様](docs/reference/architecture/platform.md)：公開APIの契約と運用上の動作を確認します。
- [通信要件とネットワーク設計](docs/reference/architecture/network-communication-requirements.md)：業務・保守・Azure基盤通信、[NSGの全規則と判断](docs/reference/architecture/network-security-design.md)、[Firewallの全規則と判断](docs/reference/architecture/firewall-policy-design.md)、[検証と実証結果の管理](docs/testing/network-security-validation.md)を対応付けます。
- [Foundryモデルカタログ](docs/reference/gateway/foundry-model-catalog.md)：初回に配備するモデルと選定時の確認先を参照します。
- [TIPS: Foundryモデルを配備・更新する](docs/tips/foundry-model-deployment.md) — 初回配備、増枠、稼働中のモデルの版変更と終了を確認します。
- 独立VNetで初回構築と受入を終えた後、必要な場合はハブ側の出口FW、DNS、Private DNSゾーン、経路伝搬を変更します。 [構築後に企業ハブへ接続する（任意）](docs/tips/hub-spoke.md)
- 会社の踏み台を使う場合は、管理VMのプライベートIPへの到達性に応じて接続方法を選びます。 [企業の踏み台への切替](docs/tips/management-jump-host.md)
- Windows管理VMの保守は、承認済み踏み台から作業担当者のEntra IDでRDP接続します。 [BastionからWindows管理VMに接続する手順](docs/tips/bastion-entra-rdp.md)
- [テスト・検証](docs/testing/README.md)：構築テスト・動作テストの対象、手順、受入条件と、検証用の補助資料をまとめています。
- [TIPS: CodexをAIゲートウェイにOAuthで接続する](docs/tips/codex-gateway-oauth.md) — Azureポータルで専用アプリを登録し、端末でCodexを手動設定する任意の手順。
- [音声の回帰試験画面](tests/browser/realtime.html)：`scripts/clients/realtime_browser.py`のローカル専用relayで利用します。PortalやGatewayのAzure配備には含めません。
- [開発共通ルール・保守手順](DEVELOPMENT.md)：コーディング規約、[テストの共通ルール](DEVELOPMENT.md#テストの共通ルール)と[実行方法](DEVELOPMENT.md#テストの実行方法)、任意の配備補助を扱います。

[ドキュメント目次](docs/README.md) · [勉強会動画](docs/videos.md)

## ライセンスと開発方針

本プロジェクトの独自ソフトウェア・文書・図は [Apache License 2.0](LICENSE) で提供します。第三者のライブラリ・素材は各権利者の条件に従い、音楽・人物イラスト・ブランド素材・音声サンプルなどの扱いは [MEDIA-LICENSES.md](MEDIA-LICENSES.md) を参照してください。egakumiの名称・ロゴについて、商標の使用許諾を与えるものではありません。

設定例は架空値であり、実環境での動作確認を示すものではありません。実環境の設定・作業記録は環境別の`.local/<environment>/`へ保護保存し、公開側へ転載せず、[共通ルール](AGENTS.md)に従ってください。

clone後は`python3 -I -B scripts/install_git_hooks.py`でローカルの混入検査を有効にします。[検査の範囲・GitHub Actions・許可リストの管理](docs/public-data-guard.md)も確認してください。
