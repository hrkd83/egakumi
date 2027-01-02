# 18. 初回構築の受入を確認する

前：[17. 監視ダッシュボードの個別配備](17-deploy-dashboard.md) · [README](../../README.md)

[基盤構築](05-build-infra.md)、[構築結果の確認](06-verify-infra.md)、[4アプリのフェデレーション資格情報の照合](12-entra-graph.md#12-5-照合担当がentraとapimの設定を確認する)、[Foundryモデルの個別配備](14-deploy-foundry.md)、[Gateway配備](15-deploy-gateway.md)、[Portal配備](16-deploy-portal.md)、[監視ダッシュボードの個別配備](17-deploy-dashboard.md)が完了した独立VNet環境を対象にします。配備結果と実際のAPI・認証・運用の確認結果を記録します。

<a id="finalize-construction"></a>

## 構築記録を保管する

**長時間の受入試験に入る前に、ローカルPCで構築記録を保管して一時許可を終了します。** PII 専用中継、Gateway、Portal の配備、SQL 移行と一時権限の回収が終わったことを確認します。まだ配備のやり直しが必要な場合は[第05章の `close`](05-build-infra.md#construction-access)で一旦閉じます。

### 保管対象と本人の権限を確認する

同じチェックアウトの `.local/<environment>/` と稼働中の環境を照合します。従来の手順で複数端末に記録が分かれている場合は、[移行時の引き継ぎ](13-prepare-management-vm.md#existing-handoff)で現行版を特定します。保存する本人のAzure CLIの接続先と、専用コンテナーだけに付与した [Storage Blob Data Contributor](05-build-infra.md#maintenance-access) を確認します。

| 対象 | 保管方法 |
| --- | --- |
| `params.local.json` と対象の `state/` | [維持管理資料の世代管理](../operations/maintenance-records.md)に従い、`constructionAccess` の指定を含む入力の原本と、基盤・Foundry・PII 専用中継・Gateway・Portal の配備、ビルド、鍵の版など必要な記録を1世代として保管します。 |
| `secrets/`、`evidence/`、個別の詳細記録 | 復旧・撤去に必要なものを選び、秘密入力は承認された秘密保管先へ、証跡は閲覧権限と保存期間を定めた別の保護領域へ保管します。 |
| `generated/`、ロック、`.azure/`、認証キャッシュ | 維持管理資料に含めません。`.local/` 全体の同期・転送も行いません。 |

全環境で [第15章の PII 専用中継](15-deploy-gateway.md#pii-relay)の `state/pii-app-deployment.json` と `state/pii-rest-deployment.json` がそろい、両方が `targetVerified: true` であることを確認します。Responses WebSocket を有効にした場合は `state/pii-websocket-deployment.json` も同様に確認します。

### 作業PCで保存して一時許可を終了する

作業PCのリポジトリ直下で `finalize` の計画を確認してから反映します。SQLにPrivate Endpointで接続した場合や、既に `close` で一時許可を回収した場合も実行します。[専用Blobの標準ホスト名](05-build-infra.md#maintenance-access)が公開IPに解決されることを確認してください。管理VM専用のPrivate Endpointへ常に解決される社内DNS環境では、この手順を実行できません。

`finalize` が専用Blobに一時許可する送信元は、[第04章の共通の送信元一覧](04-params.md#construction-sources)で決まります。

| `constructionAccess.sourceIps` | 確認すること |
| --- | --- |
| 指定あり | 第05章と共通の一覧に、専用Blobへの送信元が含まれていること。指定範囲だけを使い、自動検出やLog Analyticsの検索は行いません。 |
| 省略 | Log Analyticsワークスペース `log-<stem>` で `StorageBlobLogs` を検索できること。専用Blobに対する本人の `ListBlobs` 要求と一致する拒否ログから、送信元の公開IPv4を1件取得します。ログの到着まで時間がかかる場合があります。 |

`finalize` は `maintenance` コンテナーへの保存と読み戻しを行い、構築用の許可を回収して `construction-complete` コンテナーに終了を記録します。初回の `save` は不要です。終了後は `params.local.json` に送信元の指定が残っていても一時アクセスを再開できません。

```powershell
python -I -B scripts/operations/construction_access.py finalize --config "$env:DEPLOY_PARAMS_FILE"
python -I -B scripts/operations/construction_access.py finalize --config "$env:DEPLOY_PARAMS_FILE" --execute
python -I -B scripts/operations/construction_access.py status --config "$env:DEPLOY_PARAMS_FILE"
```

POSIXでは `python` を `python3`、`$env:DEPLOY_PARAMS_FILE` を `$DEPLOY_PARAMS_FILE` に読み替えます。

**事前確認での停止を含め、中断・失敗した場合**は、同じ作業PCで `status` の各対象を確認します。終了コードが `0` でも許可が開いている場合があります。許可が残っていれば[回収手順](../operations/construction-access.md#長時間の中断通信断と回収)の `close --execute` を実行し、再度 `status` で閉鎖を確認します。保存と回収の状況を照合し、原因を解消してから `finalize` を再実行します。

次を照合し、結果を `.local/<environment>/evidence/18/` に記録します。

1. SQL、維持管理資料のストレージ、対象のFoundryのパブリックネットワークアクセスが無効で、構築用の許可規則が残っていないこと。監査Blobは構築用のIP許可を外し、Azure Monitorの転送に必要な例外と既定の拒否を維持します。Azureの終了印があり、作業PCの `state/construction-access.json` が `status: finalized` であることを確認します。
2. 一時許可を使った場合は、同じ作業PC・本人・公開経路からの新規接続がネットワーク設定により拒否されること。SQLを一時許可した場合は次のコマンドで両DBへの拒否を確認します。認証切れやツールのエラーは通信経路を閉じた証明になりません。

   ```powershell
   python -I -B scripts/operations/construction_access.py check-sql --config "$env:DEPLOY_PARAMS_FILE" --expect-denied
   ```

3. 今回の保管用に付与した一時権限を回収したこと。以降の更新は[管理VM](../operations/management-vm-access.md#管理-vm-から配備する)で行い、作業PCからの一時アクセスを再開しません。

### 管理VMで最新版を復元して確認する

運用担当者が[管理VMに本人接続](../operations/management-vm-access.md#付与と接続)し、[配備ツール](13-prepare-management-vm.md#management-tools)と同じ版の新しいチェックアウトを用意します。本人のAzure CLIでテナントとサブスクリプションを照合し、専用コンテナーの[読み取り権限](05-build-infra.md#maintenance-access)を確認します。Blobの標準ホスト名が管理VMから対象のPrivate EndpointのIPに解決されることを確認して実行します。

```powershell
$env:DEPLOY_ENVIRONMENT = '<構築時と同じ環境名>'
$env:DEPLOY_PRODUCT = '<構築時と同じ製品名>'
python -I -B scripts/operations/maintenance_records.py restore --environment "$env:DEPLOY_ENVIRONMENT" --product "$env:DEPLOY_PRODUCT"
python -I -B scripts/operations/maintenance_records.py verify --environment "$env:DEPLOY_ENVIRONMENT"
```

復元と照合が成功し、初回に保存した世代と一致することを確認します。既存のファイルに差異があれば上書きせず原本を残して調査します。運用では[最新版を取得し、変更後に新しい世代として保存](../operations/maintenance-records.md)します。公開HTTPSは接続が許可された端末から、管理VMへの本人接続とPrivate Endpointはそれぞれ実際の経路で確認します。

`azd down` は管理VMと維持管理資料専用のストレージも削除します。`params` と `state` は[撤去作業](../operations/teardown.md#撤去する)が完了するまで作業端末の保護領域に保持します。撤去後の保管は不要です。

## 配備結果・公開DNS・TLS

1. 共用基盤の構築、Foundryモデル・Gateway・Portalの個別配備の終了コードがそれぞれ `0` であることを確認します。今回の `.local/<environment>/state/` の `latest.json`、`foundry-deployment.json`、`gateway-deployment.json`、`portal-deployment.json` を、対象サブスクリプションとリソースグループに照合します。個別配備の記録では `status: deployed`、Portal では `publicHealthVerified: true` も確認します。
2. `state/public-dns.json`でGateway・Portal用Aエイリアスの接続先が、`latest.json`の`outputs.gateway.publicIpId`と一致することを確認します。公開TLS Jobの発行結果と、チャレンジ用CNAME 2件が検証専用ゾーン内の予定した宛先を指すことも照合します。公開HTTPSは「GatewayとPortalの実接続」の操作で確認します。 [公開DNSとACME検証](02-public-dns.md)
3. Azure Portalで対象の5つのリソースグループ、APIM・Foundry・Document Intelligence・App Gateway、選択したモデル、Portal・Brokerの状態を確認します。Portal本体への切替後に、許可された接続元から公開`/api/health`がHTTP 200を返すことと、App GatewayのPortalバックエンドが正常であることを確認します。管理VMからPortal内部VIPのTCP 443・31443への接続は拒否されます。 [FoundryとDocument Intelligenceの配置](../reference/configuration/capacity/foundry.md)・[Portalの保守確認](../operations/management-client.md#portal-の公開経路とバックエンドを確認する)
4. `latest.json` の `outputs.foundryProjects` から、対象環境の language・audio・creative・workflow のプロジェクトを特定します。各プロジェクトの権限を持つ利用者が、親 Foundry の Private Endpoint に到達できる経路から新しい Foundry ポータルを開き、該当プロジェクトの概要を表示できることを確認します。**Build** → **Models** の一覧を `state/foundry-deployment.json` に記録された対象アカウントの配備と照合します。 [Foundryとプロジェクトの配置](../operations/foundry.md#foundryとプロジェクトの配置) · [Foundryでモデルを確認する手順](https://learn.microsoft.com/en-us/azure/foundry/tutorials/quickstart-create-foundry-resources#verify-team-member-access)

## 管理経路と一時権限を確認する

- 承認済み踏み台から本人の Entra ID で Windows 管理VMへ RDP し、Windows 上の Azure CLI から許可された操作ができることを確認します。回収前後は同じ操作を新規ログインで試し、回収後の拒否と残存 RDP セッション終了を確認します。踏み台以外からの RDP 拒否と復旧用アクセスも確認します。 [管理VMの接続と回収](../operations/management-vm-access.md)
- SQL・Key Vault・監査 Blob は、Windows 管理VMで標準ホスト名が Private Endpoint の IP に解決されることを確認し、本人への権限付与前・付与中・回収後に対象操作を確認します。SQL の移行中に、通常運用者の実効 RBAC が移行 Job の起動・変更・exec と ID の割当を許可していないことも確認します。 [SQL保守手順](../operations/management-sql-access.md)
- 空の環境から公開 TLS の初回発行と Gateway・Portal の配備を行い、非公開 ACR の読み取りを各 App・Job で確認します。一時LinuxビルドVM・NIC・ディスクとロールの回収を読み戻します。中断後の再実行と期限切れ資源の回収を照合してから、撤去手順で残存を確認します。 [撤去と一時ビルド資源の回収](../operations/teardown.md)

## GatewayとPortalの実接続

Foundry の `state/foundry-deployment.json` と、Gateway の配備結果で実際に公開された操作を照合します。利用予定のモデルは配備名・版・SKU を受入記録に控え、公開操作の要求形式・応答・利用する上限を実際の呼び出しで確認します。モデルの配備見送りに伴って公開されない操作や通信方式は、対象外と理由を記録します。Graph、Speech、文書解析など独立した API は、各サービスの公開操作で確認します。

| 確認範囲 | 合格を判断する操作 |
| --- | --- |
| フェデレーション資格情報 | 対象環境のPortalとBrokerのContainer Appに、それぞれの認証専用マネージドIDが割り当てられている。Entraアプリの発行者・サブジェクト・オーディエンスを、共通テナントと各IDのPrincipal IDに照合する |
| APIMの製品と購読 | Developer Portalが無効であること、`core-entra-model-users` が購読不要、`Released APIs` が購読必須であることを確認する。各製品の所属APIを配備定義と照合し、初期構築がアプリ用の購読を作成していないことを確認する |
| Gateway認証 | `Gateway.Invoke`を持つ利用者のBearerで、対象APIの実応答を確認する。無効な認証が拒否されることも確認する |
| Gateway経由のGraph | 本人のBearerで呼び、APIアプリを使うOBOで実際に利用者のGraph情報を取得する |
| Portal認証 | Microsoftサインインとサインアウト、許可されていないテナントの拒否を確認する |
| PortalでのAPI試用 | API試用が有効な環境で、新しいPortalセッションの初回サインインからそのまま「試す」を実行する。本人のBearerで公開されている JSON・SSE・音声・MCP の代表APIを呼び、Graphで本人プロフィールを確認する。試用の接続情報がない既存セッションや追加認証では、同じアカウントで接続できることを確認する。OAuthの戻り先を照合し、別アカウント・期限切れの取引・ログアウト後の利用が拒否されることを確認する |

購読キーを利用する場合は、管理者が[AzureポータルのAPIMで製品 `Released APIs` に発行した購読](../operations/access-and-keys.md)で、次の項目も確認します。製品内の別APIも同じ購読の対象です。試験用購読の停止は試験終了時に行い、運用中の購読は変更しません。

| 確認範囲 | 合格を判断する操作 |
| --- | --- |
| 例外発行の購読キー | 製品内のAPIを呼び、GraphではCredential本人確認とCM接続も確認する。製品外の保護対象APIがあれば拒否を確認する。試験用購読を停止した後は、停止前に利用できたAPIで拒否を確認する |
| Portalでの購読キーによるAPI試用 | 各APIの「試す」で購読キーを選び、入力した内容で実行する。Graphは同じ画面で本人認証後の再試行・継続利用・更新、文書は結果取得、音声は通話の停止まで確認する。無効なキーで拒否され、Entraで再送されないことを確認する。 |
| Portalでの購読キーの接続テスト | サインイン後に製品の購読キーを手入力し、Responses または Graph の接続結果を確認する。無効なキーで拒否されること、Graph の `409 ConnectionRequired` が本人接続を必要とする状態として表示されることを確認する。 [Portal認証の受入条件](../testing/portal-authentication-tests.md#認証切替復旧試験) |

対象APIの通常HTTP・SSE・WebSocket・MCPは、使う方式ごとに応答を確認します。 [統合試験の手順](../testing/integration-tests.md) · [Portal認証の試験](../testing/portal-authentication-tests.md)

HTTPからHTTPSへのリダイレクトとHTTPSの正常応答を確認します。構築後に公開入口を絞った環境では、許可した接続元から両方を再確認し、許可範囲外からは接続が拒否されることを確認します。許可した接続元で新しいセッションを使い、PortalサインインとAPI試用も確認します。 [公開入口の制限](../operations/network-security-groups.md#構築後に公開入口を絞る)

### 入力マスキング

全環境で公開可能な合成テキストを使い、Responses の HTTP/SSE 経路で結果を確認します。実際に公開した Chat Completions と対象の画像生成も照合します。配備記録の `targetVerified` はリソースの照合結果です。実通信の結果は別途記録します。

- **PII 専用中継**では、専用アプリが `Running` で最新リビジョンが `Ready` であることを確認し、APIM の転送先を照合します。`X-PII-Masking: true` で送った履歴に短い断片を一つ追記し、[検査記録の集計](../../apps/pii-relay/README.md#pii-の検査記録)で新規検査が追加分に限られること、両方の入力にマスクが適用されることを確認します。新しいプロセスで同じ履歴を送った場合は Cosmos DB の記録の再利用も確認します。
- **マスキングを省略する要求**では、対象操作に `X-PII-Masking: false` を指定しても専用中継を通り、検査だけを省略することを確認します。Responses はどちらの設定でも[同じ画像保持条件](../reference/gateway/apim-policy-catalog.md#responsesの入力画像)を適用します。
- **Responses WebSocket** を使う場合は、同じ条件の REST とマスキングの結果が一致することを確認します。HTTP 101、同一接続での差分送信、切断後の旧 ID を使わない文脈再送と再検査、接続と推論ごとの本文監査を照合します。[カタログ同期](15-deploy-gateway.md#responses-catalog)の結果と実際に使われた通信方式も確認します。音声 WebSocket の本文は監査対象外です。

組み込み Web 検索の最終クエリの検査は受入の対象外です。受入結果と未確認事項は環境の保護領域に記録します。

## 初回のネットワークと本文監査の受入

| 確認範囲 | 合格条件 |
| --- | --- |
| NSG・実効ルート | Private Endpoint用NSGで証明書用の受信優先度231〜233と監査用の237〜239が併存し、同一方向の優先度が重複していない。Portal・Broker・公開TLS証明書Job・監査中継・PII 専用中継・Firewall CAの各ACA用NSGで、受信・送信の末尾Denyを確認する。App Gatewayから基盤Firewallを経由する監査中継・Portal宛と、監査中継からAPIMへの直接HTTPSを照合する。APIM業務HTTPSへの未許可元からの直通と、Portal用ACAからBrokerへの直接接続は拒否される。 |
| TLS検査・基盤依存 | App Gatewayの監査中継・PortalのHTTPSプローブが正常。Firewallで両経路のTLS検査・IDPS設定を確認し、正規の正常通信を照合する。Private EndpointのDNS応答と、ACRからのイメージ取得、App／Jobの起動・スケール、SQL・Foundry・Document Intelligence・Event Hubsへの必要な通信を確認する。 |
| Private EndpointとVaultの権限 | 業務用・APIM専用・公開TLS用のVaultのFQDNがそれぞれ自身のPEに解決される。APIMが専用VaultからNamed Valueを取得・更新でき、業務用・公開TLS用VaultからのSecret読取は拒否される。Brokerは専用Vaultの共有鍵で起動し、専用Vaultの他Secretの読取は拒否される。App Gatewayの証明書参照が公開TLS用Vaultを指していることも確認する。 |
| 通常HTTP・長時間SSE | 代表 API で合成入力と実際に返った JSON を記録する。SSE を公開している場合は、標準 HTTPS 443 の実経路で240秒超と15分の配信を確認し、終端まで完走する。途中切断は正常終了と区別できる。App Gatewayが入口証明を設定して正規の要求を通すことと、APIM側のポリシー試験で入口証明が成立しない要求を403で拒否することは個別に確認する。 |
| Event Hubsから監査Blobへの保存 | 一時付与のStorage権限を回収した状態で、Event Hubs Captureが`plat`の`gateway-audit-payload`へAvroを書き込み、索引Jobの結果から対象Blobを特定できる。APIM・App Gatewayの相関情報と監査 ID を照合し、合成 JSON の入出力を読み戻す。SSE を公開している場合は、配信の内容・連番・終端も読み戻す。合成の資格情報が保管内容や監視ログに残らず、対象プロファイルの保持設定が適用されている。 |
| 同じ環境での再開 | [基盤構築の再開手順](06-verify-infra.md#失敗した場合)に沿って配備し、既存のPE、Vault、APIMの参照と公開HTTPSを維持できる。既存のSecretを使う再実行で不要なSecretの版を作成しない。 |

本文と接続の保護証跡は`.local/<environment>/evidence/`へ保存します。試験本文には合成データを使います。 [ネットワークの受入条件](../testing/network-security-validation.md#実環境の受入確認) · [本文監査の受入条件](../reference/audit/gateway-payload-audit-design.md#受入条件)

監査Blobの保持ポリシーは `prod` が `Locked` 2,557日、`stg` と `dev` が `Unlocked` 21日です。本番の保護試験では、合成Blobの上書きと削除を試し、Azureが `Locked` により拒否することを確認します。 [監査Blobの保持設定](../../infra/config/capacity/storage.json)

## Gatewayと本文監査の負荷試験

公開 Gateway に単発の合成要求を送り、正常応答、対象 API で有効な入力マスキング、監査 Blob の読み戻しを確認してから、一時権限の回収前に実施します。`dev` と通常の `stg` では、少数の要求を同時に送り、各要求が完了し、対応する監査本文を読み戻せることを確認します。本番容量を判定する対象は `prod` と、容量・バックエンド条件を `prod` に揃えた `stg` です。 [環境ごとの受入範囲](../reference/configuration/environment-capacity.md#環境ごとの役割)

1. 対象環境の容量・クォータに合わせて試験時間、RPS、同時接続数の上限を決めます。Gateway の容量試験には合成バックエンドと負荷生成端末を用意します。実モデルの供給能力を調べる場合は、配備ごとの割当済みクォータの範囲で測ります。ローカルで中継を比較する場合は、監査の受信を模擬する YARP 試作を使います。 [YARP試作の試験手順](../../tests/audit/yarp/README.md#試験)
2. 少数の HTTP 要求から始め、SSE を公開する環境では両方を混在させます。負荷生成端末の送信実績と同時接続の実数を確認しながら段階的に増やします。本番容量の受入では通常ピークを60分、その後に2倍の負荷を15分かけ、接続時間を延ばす条件と縮退時の余力も測ります。継続する 5xx、監査欠損、クォータ超過が見えた段階で増加を止め、原因を記録します。 [負荷の段階と暫定合格条件](../testing/gateway-capacity.md#azureでの受入目標)
3. 各段階で通常 HTTP の完了時間と SSE の最初のイベントまでの時間、イベント間隔の p50・p95・p99、正常完了率、429・5xx・タイムアウト・意図した切断の件数を記録します。監査中継での滞留、Event Hubs の受理、Capture から索引・Blob までの遅れを確認し、合成本文と連番・終端を送信側と照合します。
4. `.local/<environment>/evidence/` に、対象プロファイル、試験日時、経路、設定した負荷と実測値、段階ごとの合否・中断理由を保存します。本番容量は目標負荷で正常完了率99.9%以上、比較経路に対する追加遅延が規定内、説明できない監査欠損・重複が0件であることを含め、各受入目標で判定します。目標まで送信できなかった段階は未検証とし、再試験条件を記録します。

## 本文監査の短期ライフサイクル

`stg` または `dev` で、合成データを使って実際のCaptureから復元・削除まで確認します。各日数はBlobの作成・最終更新・最終層変更時刻から判定します。ライフサイクルの初回開始には最大24時間かかり、各操作は条件を満たした後の実行で適用されます。 [プロファイル別の設定](../reference/configuration/capacity/storage.md) · [Azureのポリシー実行](https://learn.microsoft.com/en-us/azure/storage/blobs/lifecycle-management-overview#policy-execution)

1. Azureで対象環境の監査Storageのライフサイクル設定を読み戻します。`gateway-audit-payload` と標準診断の監査コンテナーで、保持ポリシーが `Unlocked`、保持期間が21日になっていることを確認します。
2. Gatewayへ識別可能な合成リクエストを送り、CaptureされたAvroと `gateway-audit-index` の索引を照合します。対象Blobに合成イベントだけが含まれることを確認し、監査ID、Avroのパス、連番、作成時刻、最終更新時刻を保護証跡へ記録します。
3. 作成後1日を超えた後のライフサイクル実行でColdへ移ったことを確認します。Archiveの受入前に、索引Jobの通常走査の遅れと14日の再走査の進捗を確認し、対象Blobの索引が揃っていることを読み戻します。最終更新後16日超かつ最終層変更後2日超の条件を満たした後、Blobの層がArchiveになり、索引がオンラインで参照できることを確認します。ライフサイクルの処理時刻・結果はBlobのプロパティと利用可能なAzureログで照合します。 [ライフサイクル実行の監視](https://learn.microsoft.com/en-us/azure/storage/blobs/lifecycle-management-policy-monitor)
4. 索引が参照できる間に、対象のArchive原本を層移行ルールの範囲外にある許可済みのオンライン調査先へコピーして復元します。コピー完了後、監査ID・連番・本文と、原本のArchive層を照合します。標準優先度の復元は最大15時間かかる場合があります。 [Archiveからのコピー復元](https://learn.microsoft.com/en-us/azure/storage/blobs/archive-rehydrate-overview)
5. 索引Blobは作成後21日を超えた後のライフサイクル実行で削除されたことを確認します。監査本文の通常運用での削除を試験するときは、21日の保持期間と復元の検証が完了してから、承認済みの合成Blobだけを手動で削除します。Azure環境の撤去は[撤去手順](../operations/teardown.md#撤去する)に従います。試験結果と処理時刻を `.local/<environment>/evidence/` へ保存します。

Coldで90日未満のうちにArchiveへ移行する場合や、Archiveで180日未満のうちに削除する場合は早期削除料金が発生し得ます。復元にも取り出し・操作の料金がかかるため、少量の合成データで確認します。 [アクセス層と料金](https://learn.microsoft.com/en-us/azure/storage/blobs/access-tiers-overview)

## 監視・保守の受入

- [第17章の表示確認](17-deploy-dashboard.md#verify-dashboard)を運用担当者の権限で行います。実接続の試験時間を選び、全体概要、個別のグラフ、Azure Monitor の元の指標を同じ対象・集計方法で照合します。未取得の指標は理由と再確認の要否を記録します。
- 証明書専用ACA Jobの初回発行と定期更新設定、DNS用UAMIの関連付け・DNS側RBACを確認します。 [証明書用Job](../operations/certificate-jobs.md)
- [第07章の通知先](07-notification-recipients.md)と[第08章の受信結果](08-notification-test.md)を照合します。`params.local.json` の宛先とアクショングループの受信者、各監視規則の通知先、有効状態を再確認します。
- 受信保留や一部の宛先への不達があれば、監視の受入は未完了です。[監視の受入試験](../testing/notification-alerts.md)で規則の評価、発報と復旧、受信を分けて確認し、結果と未確認事項を `.local/<environment>/evidence/18/` に記録します。

## 構築後の運用へ進む

保管と復元の確認後、[更新と運用](../operations/README.md)へ進みます。構築試験を終えて資源を削除する場合は[撤去手順](../operations/teardown.md#撤去する)に従います。

企業ネットワークへ接続する場合は、この章の受入を終えてから、必要な切替を行います。 [構築後に企業ハブへ接続する（任意）](../tips/hub-spoke.md)
