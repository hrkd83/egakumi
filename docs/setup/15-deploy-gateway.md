# 15. Gatewayを個別配備する

前：[14. Foundryモデルを個別配備](14-deploy-foundry.md) · [README](../../README.md) · 次：[16. Portalの個別配備](16-deploy-portal.md)

第14章で確認した Foundry の配備結果を使って Gateway の公開対象を決める。**新規構築では手順 1〜3 の後、[手順 6-1](#6-1-鍵専用アプリapim-の接続先を順に用意する) で PII 専用中継を配備する。** 続いて手順 4 で Broker と Credential Manager の本人接続基盤を配備し、APIM の API 定義、バックエンド、ポリシー、製品を登録する。 [監査の構成と受入条件](../reference/audit/request-body-audit.md)

| `apps` 配下の資材 | Gateway個別配備での役割 |
| --- | --- |
| [api-gateway](../../apps/api-gateway/README.md) | 統合配備のBicep、Credential Manager設定、API定義、APIMポリシー、Gateway入口のWAF設定 |
| [credential-broker](../../apps/credential-broker/README.md) | Broker本体、credentials DB、SQL初期化、定期照合ジョブ、Codex 向けモデル一覧 |
| [pii-relay](../../apps/pii-relay/README.md) | APIM の後段で対象 REST と Responses WebSocket の入力を処理し、Foundry へ転送 |

対応表をAzure SQLで管理し、同じ本人には同じCM接続を再利用する。クライアントは論理名`graph-delegated`を指定し、基盤が設定されたプールから割当先を選ぶ。共通configの初期`pool.count=12`・`pool.capacity=8000`を使い、内部の物理名`graph-delegated-a`〜`graph-delegated-l`を保持する。UPNは表示と初期命名に使い、本人確認にはEntraのテナントID・オブジェクトIDを使う。

本書は[第04章](04-params.md)で用意し、第09〜12章でアプリ登録情報を追記した`DEPLOY_PARAMS_FILE`と、第01章で決めた`DEPLOY_ENVIRONMENT`を使う。

## 1. APIMとEntraの引き継ぎを確認する

標準構成では実行時に言語用 Foundry の配備を全ページ読み、Responses が有効な配備を Broker に渡す。計画時はこの照会を保留する。配備名ごとの手入力は不要。意図的に候補をゼロ件にする場合の指定と、構築後の再取得は [一覧の同期手順](../operations/foundry.md#responsesの一覧を同期する)を参照する。

[第12章](12-entra-graph.md)でAPIMプロバイダーの準備と[Entraの照合](12-entra-graph.md#12-5-照合担当がentraとapimの設定を確認する)が完了したことを確認する。同じ環境の `.local/<environment>/state/credential-provider-federation.json` で `entraFederationVerified: true` を確認する。

## 2. 本人接続の設定を確認する

paramsの`credentialProviders.graphDelegated`にはGraph用アプリのClient IDを設定する。共通configでは表示名とプール設定を管理する。`config.gateway.authentication.credentialLogin`にはプロバイダー選択とセッション設定を置く。標準の論理名は`graph-delegated`で、テナントには共通の`tenantId`を使う。最終構成の本人確認には`gateway.authentication.credentialLogin.identity`を必須とする。

```bash
python3 scripts/deployment/lifecycle.py validate --config "$DEPLOY_PARAMS_FILE"
```

Broker SQLのvCore数・最大データ容量はparamsの `capacity.brokerSql` で指定する。バックアップ・ゾーン冗長化は[サービス別config](../../infra/config/capacity/azure-sql.json)の `credentialBroker` に従う。

## 3. 基盤とDBAの配備経路を確認する

[基盤構築](05-build-infra.md)を済ませ、対象SQLサーバー・`credentials` DB・Private Endpoint・マネージドIDが揃っていることを確認する。APIアプリのGraph委任 `User.Read` への管理者同意も確認する。

第14章で配備した Foundry のモデルを確認する。`.local/<environment>/state/latest.json` と `state/foundry-deployment.json` は、計画の確認と調査のために保管する。通常の反映では、今回の入力から対象を決め、Azure で稼働中の基盤とモデルを照合する。 [Foundryの配備記録と引き継ぎ](14-deploy-foundry.md#14-3-配備記録を確認して引き継ぐ)

共通基盤とGatewayの設定は同じparams・保護stateを使う。Gateway工程は基盤にあるcredentials DBのスキーマ、本人接続に必要なCM権限、Broker、照合ジョブ、APIM APIを配備する。

第05章で作成した PII 専用のサブネットと内部環境、Cosmos DB、Private Endpoint を確認する。専用中継の実行 ID に検査記録の読み書きと Azure Language の検査権限が必要になる。 [第05章の基盤配備](05-build-infra.md#5-4-azd-upを実行する)

APIM に修正を先行適用した場合も、今回の資材と Azure 上の定義を直接照合する。既に一致する定義は維持する。通常の配備では、前回の API 公開記録を復元する必要はない。

SQLサーバーは`sql-<stem>`、Private Endpointは`pep-<stem>-sql`。`<stem>`には環境名とプロダクト名が入る。SQLパスワード認証は無効とし、ジョブとアプリは初回からPrivate Endpoint経由でマネージドIDを使って接続する。

共有SQLの接続ポリシーはProxy固定、Private Endpointへの通信はTCP1433とする。[Proxyを採用する理由](../reference/architecture/sql-connectivity.md)に、ネットワークの制限、Portalが同じSQL接続を保持する理由、ライブラリの対応範囲と性能上のトレードオフを記載する。

構築時に指定したEntra DBAグループの担当者が初回配備と更新を行う。初期構築では第14章と同じローカルPCを使い、一時許可を閉じた場合は[第05章](05-build-infra.md#construction-access)に従って必要な間だけ許可する。運用移行後は[管理VM](../operations/management-vm-access.md#管理-vm-から配備する)からSQL Private Endpointを使う。どちらの場合も[第13章の配備前確認](13-prepare-management-vm.md#13-4-配備前確認を行う)でDBA本人の暗号化されたSQL接続と配備権限を確認する。

## 4. Gatewayを配備する

初回配備・通常更新・再試行には同じコマンドを使う。リポジトリルートで、対象環境の params を指定する。実行端末でのイメージビルドは不要。

**実行前に次の表で順序を選ぶ。** Responses WebSocket を採用する場合は、第05章から `gateway.responsesWebSocketEnabled=true` を維持する。この章の最後に [手順 6-3](#6-3-responses-websocket-を開通して試験する)で開通する。Gateway 配備コマンドだけで新規接続の受付は始まらない。

| 状況 | この章での実行順序 |
| --- | --- |
| 新規構築（全環境） | 先に [手順 6-1](#6-1-鍵専用アプリapim-の接続先を順に用意する) の `keys` → `app` → `rest` を完了する。ここに戻り Gateway を 1 回配備し、手順 5 の本人接続試験、手順 6-2 の REST 試験へ進む |
| 更新・再試行 | 専用中継を更新する場合は先に手順 6-1 の該当工程を実行する。Gateway の更新は手順 4・5 の後、手順 6-2 で確認する。[中断後の再開条件](../operations/deployment.md#pii-専用中継と-responses-websocket-を切り替える)も参照する |

**既存環境では、反映前に公開済みの対象操作と親 API のポリシーを照合する。** 専用中継への移行が済んでいない場合は通常更新を中止する。特に画像生成で操作側の固定 URI が親 API の選んだ内部 URI を上書きすると、転送先とパスが一致しない。対象リビジョンと公開範囲を確認し、専用中継への移行を別途計画する。更新が終わったら [Broker に残る入力検査用権限と通信規則](../operations/deployment.md#移行後に-broker-の入力検査用権限と通信規則を整理する)を照合する。

```bash
python3 scripts/deployment/deploy_gateway.py \
  --config "$DEPLOY_PARAMS_FILE"

python3 scripts/deployment/deploy_gateway.py \
  --config "$DEPLOY_PARAMS_FILE" \
  --execute
```

WindowsのPowerShellから実行する場合は、第13章で準備したチェックアウトと保護paramsを確認し、DBA本人のAzure CLIセッションで同じコマンドを使います。

```powershell
python -B scripts/deployment/deploy_gateway.py --config "$env:DEPLOY_PARAMS_FILE"
python -B scripts/deployment/deploy_gateway.py --config "$env:DEPLOY_PARAMS_FILE" --execute
```


最初のコマンドは、Azure への書き込みを行わず `.local/<environment>/state/gateway-plan.json` を作る。基盤記録がない場合や、自動選定に必要な Foundry のモデル記録だけが欠けている場合は、Azure から不足分を読み取る。計画で対象環境・API・依存先を確認し、`--execute` で次を順に実行する。

1. 共通基盤を照合し、認証窓口の公開ソースだけをビルド入力にまとめる。
2. 専用サブネットに一時LinuxビルドVMを作成し、対象リポジトリにだけ書き込めるIDで非公開ACRに登録する。実際のdigestを取得し、そのVMと一時権限を回収する。 [ACRのABACリポジトリ権限](https://learn.microsoft.com/azure/container-registry/container-registry-rbac-abac-repository-permissions)
3. 基盤のDBとマネージドIDを参照し、第12章で準備したCMプロバイダーへ必要なアクセスを設定する。認証窓口の専用鍵とSQL初期化ジョブも配備する。
4. DBA本人の接続で、専用スキーマIDの一時ユーザーと `db_owner` を `credentials` DB内に作成する。同じdigestのSQL初期化Jobがスキーマとプール台帳を準備し、実行用ID・照合用IDに必要なオブジェクト権限を設定する。初回はスキーマ版4まで適用し、再試行では適用済みのスキーマと既存データを引き継ぐ。
5. Jobの成功・失敗どちらでも、移行用ユーザーを回収する。SQL初期化と回収を確認してからContainer App、定期照合ジョブ、APIMの名前付きの値とバックエンドを配備し、認証窓口の正常起動を確認する。Broker のヘルスプローブは `/health/gateway-caller-v1` で SQL 版4とユーザー主体用の列を検査する。初期化または回収に失敗した場合はアプリ更新とAPI登録を停止する。
6. API・バックエンド・ポリシー、OAuth用の購読不要製品 `core-entra-model-users` と購読必須製品 `Released APIs` を反映する。利用者向けの購読キーは発行しない。必要な診断ログと初期サンプルの整理も行う。

**APIM への反映範囲を確認する**

初回は社員向け経路を閉じて API を配備し、生成した設定と管理面の読戻し結果を照合してから製品に関連付ける。通常更新では今回の定義と Azure の現物を比較し、差分だけを適用する。例えば `core-common-authentication` の本文だけが変わった場合は、各 API の再配備や社員向け製品からの一時的な切り離しは行わない。

`--execute` の APIM 工程では、反映前に作成・更新・撤去の件数を表示し、対象の相対パスを `state/gateway-api-changes.json` の `create`・`update`・`delete` に保存する。この記録は APIM 子資源の変更予定を示す。コマンドは確認待ちを挟まず続行する。Broker や SQL などの先行工程、WAF、初期サンプルの整理結果は各工程の記録で確認する。 [APIMの管理範囲と変更時の確認](../operations/apim.md#apiポリシー購読を変更する)

共通認証のNamed Valuesは、`tenantId`とAPIアプリの`audience`をparamsから、委任スコープ`Gateway.Invoke`を構築資材から、利用上限を標準configから取得して生成する。

初回配備とステージ開始前の再試行では、APIMが作成した既定のEcho APIを読み取りで確認する。対象APIMの初期リビジョンだけを許容し、業務APIの配備が確認できてから既存のサンプル整理処理を実行する。[Microsoft Learnの既定Echo APIの例](https://learn.microsoft.com/en-us/azure/api-management/how-to-deploy-self-hosted-gateway-kubernetes-opentelemetry#generate-and-consume-the-opentelemetry-metrics)

標準 API 定義には Responses が含まれる。利用できる Responses のモデル候補は言語用 Foundry から取得する。Chat Completions や画像生成など、モデル能力表と配備済みモデルを照合して選ぶ操作は、候補が一つもなければ計画から外れる。Graph・Speech・文書解析など独立したサービスの操作は残る。通常の反映では、公開前にモデルの配備先・版・SKU を Azure から読み戻す。 [操作ごとのモデル候補](../reference/gateway/api-definitions.md#操作ごとのモデル候補)

本人接続のDB名は`sqldb-<stem>-credentials`、SQL初期化ジョブ名は`caj-<stem>-schema`、定期照合ジョブ名は`caj-<stem>-recon`。SQLの容量・バックアップ・ゾーン冗長化は`credentialBroker`設定を使う。保存データの暗号化はAzure SQL Databaseのサービス管理TDEを使う。[MicrosoftのTDE仕様](https://learn.microsoft.com/azure/azure-sql/database/transparent-data-encryption-tde-overview)

実行者には、一時LinuxビルドVMの作成・Run Command・回収、対象資源の配備、指定スコープでのロール割当と回収の権限が必要です。APIM の照合と反映には、ARM 配備の読取り・作成と `Microsoft.Resources/deployments/exportTemplate/action`、対象 APIM 子資源の読取り・作成・更新・撤去の権限を確認します。Brokerと定期照合ジョブには、基盤で定義した専用のAPIMロールを対象プロバイダーのスコープに割り当てます。

コマンドが終了コード`0`で完了し、今回更新された`.local/<environment>/state/gateway-deployment.json`が`status: deployed`になることを確認する。イメージ作成と一時資源の回収状況は、同じディレクトリの`credential-broker-build.json`に記録する。

Gatewayが失敗した場合は、基盤と配備記録を保ち、原因を修正して再試行する。同じ環境・同じソースで登録済みのイメージは再利用する。強制終了や接続断で移行用ユーザーの回収を確認できない場合は、承認済みの経路を使うDBAが次のコマンドで対象DBの一時ユーザーと残存Job実行を回収する。別の承認済み端末からも、対象環境を指定して回収できる。SQLサーバーのEntra管理者は配備中もDBAグループを維持する。

```bash
python3 -B scripts/deployment/lifecycle.py recover-sql-migration \
  --config "$DEPLOY_PARAMS_FILE" --component gateway
```

APIMに子資源が一部作成された場合や同じAPI範囲の更新時に停止した場合は、[途中失敗時の手順](../operations/deployment.md#アプリ配備の途中で失敗した場合)で再開条件を確認する。

## 5. 本人接続を試験する

API登録は手順4に含まれるため、別の登録コマンドは不要。配備完了と、Microsoftサインイン・Graphの実通信は分けて確認する。

標準のOAuth接続では、`Gateway.Invoke` を持つ本人のBearerトークンでGraph APIを呼び、On-Behalf-Of（OBO）で本人の情報を取得できることを確認する。

購読キーを利用する場合のみ、管理者がAzureポータルのAPIMで製品 `Released APIs` に発行したキーを使って、以下の本人接続も確認する。Graph APIを呼び、セッションがないときの409に含まれる認証URLを利用者へ案内する。アプリのバックエンドで完了確認・本人セッションの保存・元要求の再実行まで確認する。 [購読キーの発行](../operations/access-and-keys.md) · [本人接続の手順](../reference/identity/credential-manager-login.md)

共通ポリシーの反映先は、APIMの「API」→「すべてのAPI」のポリシー。定義は`apps/api-gateway/policies/service.xml`、適用処理は`apps/api-gateway/deploy/api_publication.py`、認証関連の生成処理は`scripts/deployment/helpers/apim_authentication.py`にある。

- 有効な本人セッションでは認証画面を挟まずGraphを実行できること。
- 本人セッションが有効な間にGraphのアクセストークンの期限を過ぎても、Credential Managerがトークンを更新し、同じ本人としてGraphを呼び出せること。
- セッション未指定・期限切れ・CM再認証時には、同じGraph APIの応答から認証を開始できること。
- 同じ人で2回サインインし、CM接続数が増えないこと。
- 別の人では別の接続になること。
- 別購読のセッションを使用すると拒否されること。
- 更新前後で既存のキー認証と保存済み`cs2`セッションが利用できること。
- CMでGatewayと異なる本人にサインインした場合や、別利用者のセッションを流用した場合に拒否されること。
- CMの切断・削除時に他の資格情報へ切り替わらず、再認証が必要になること。
- DBへの到達不能時に、本人接続APIが利用を許可しないこと。
- キー不正・権限不足・SQLや外部通信の障害を認証のやり直しに置き換えないこと。
- 初回同時サインインと空き枠の境界を、実SQLで確認すること。

本人セッションの照合・回収とSQLの復旧は[Credential Brokerの運用](../operations/credential-broker.md)を参照する。

構築後の更新と、GitHub Actionsで読み取り計画を確認する場合の設定例を参照する。 [Gatewayの更新](../operations/deployment.md#同じ環境を更新する) · [GitHub Actionsの設定例](../../.github/workflow-templates/README.md)

<a id="pii-relay"></a>

## 6. PII 専用中継を配備し、必要に応じて Responses WebSocket を開通する

新規構築では、HTTP/SSE だけを使う場合も [手順 4](#4-gatewayを配備する) の前に手順 6-1 を実行する。Responses、Chat Completions、対象の画像生成は、要求ごとのマスキング設定にかかわらず専用中継を通る。Responses WebSocket を使う場合だけ、REST の転送と検査を確認した後で開通する。

[第04章の設定](04-params.md#responses-websocket-preparation)と[第05章の基盤](05-build-infra.md)を照合する。専用サブネット、内部環境、非公開 ACR、Key Vault、検査記録用の Cosmos DB が必要になる。Responses WebSocket を採用した場合は `gateway.responsesWebSocketEnabled=true` のまま進める。初回の基盤配備で監査中継の転送準備が済んでいれば、開通時に `azd up` を再実行する必要はない。

### 6-1. 鍵、専用アプリ、APIM の接続先を順に用意する

[個別配備コマンド](../../scripts/deployment/deploy_pii_relay.py)を手順 4 と同じ環境で使う。次の 3 段階を順に実行する。各段階で先に `--execute` なしの計画を確認し、依存先が一致したら `--execute` を付けて反映する。終了コードが `0` であることと各段階の確認結果を照合してから次へ進む。

```powershell
python -I -B scripts/deployment/deploy_pii_relay.py --config "$env:DEPLOY_PARAMS_FILE" --stage keys
python -I -B scripts/deployment/deploy_pii_relay.py --config "$env:DEPLOY_PARAMS_FILE" --stage keys --execute

python -I -B scripts/deployment/deploy_pii_relay.py --config "$env:DEPLOY_PARAMS_FILE" --stage app
python -I -B scripts/deployment/deploy_pii_relay.py --config "$env:DEPLOY_PARAMS_FILE" --stage app --execute

python -I -B scripts/deployment/deploy_pii_relay.py --config "$env:DEPLOY_PARAMS_FILE" --stage rest
python -I -B scripts/deployment/deploy_pii_relay.py --config "$env:DEPLOY_PARAMS_FILE" --stage rest --execute
```

```sh
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage keys
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage keys --execute

python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage app
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage app --execute

python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage rest
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage rest --execute
```

1. **`--stage keys`** で API 用 Key Vault の入口鍵とアプリ用 Key Vault の検査記録用鍵を確認する。初回の反映時に限り、不足した鍵を別々に生成する。Broker の鍵は流用しない。有効な既存鍵は保持する。期限切れや無効な鍵、既存アプリの鍵の欠落、作成途中の記録と現物の不一致で停止した場合は、記録を残して [鍵の確認手順](../../apps/pii-relay/deploy/README.md)に従う。
2. **`--stage app`** で専用 ACA を配備する。イメージ、実行・取得 ID、アクセス権を照合し、アプリが `Running` で最新リビジョンが `Ready` であることを確認する。`GET /healthz` は起動の確認に使う。推論先や検査先との通信は手順 6-2 で確認する。
3. **`--stage rest`** で APIM から専用 ACA への内部バックエンドと入口鍵の参照を準備する。参照の成功と TLS 検証を確認する。ここでは公開済みの HTTP API の転送先は切り替わらない。

初回は同じ環境の `state/pii-app-deployment.json` と `state/pii-rest-deployment.json` の両方で `targetVerified: true` を確認する。`runtimeVerified: false` は実通信の確認が別工程であることを示す。ここで [手順 4](#4-gatewayを配備する) に戻り、Gateway の計画と反映、手順 5 の本人接続試験を終えてから手順 6-2 へ進む。

### 6-2. REST の転送先と動作を確認する

対象操作の APIM バックエンドが専用中継を指し、操作ごとの内部 URI が `/internal/pii/` に操作 ID を付けたパスであることを確認する。画像生成では操作側でその URI を上書きしていないことも確認する。

公開した Responses、Chat Completions、画像生成に合成入力を送り、マスキングの適用、`X-PII-Masking: false` でも同じ中継を通った上でマスキングを省略すること、検査失敗時の送信停止を確認する。SSE はイベントが逐次届くことを確認する。画像編集と音声の転送先も照合する。HTTP/SSE だけを利用する場合は[第16章](16-deploy-portal.md)へ進む。

### 6-3. Responses WebSocket を開通して試験する

`gateway.responsesWebSocketEnabled=true` で、Responses の HTTP API が専用中継経由で利用できることを確認する。APIM は WebSocket の接続後に各推論のトークン数を制限できないため、社員向けに明示的なトークン上限を設定している場合は HTTP/SSE を維持する。

次のコマンドで計画を確認し、REST 試験に合格したら `--execute` で反映する。初回は APIM の接続先を閉じたまま、監査中継の稼働版、専用 API、`onHandshake`、Product の所属と PII 専用 ACA を照合し、最後に接続先を切り替える。開通済みなら照合のみ行う。

```powershell
python -I -B scripts/deployment/deploy_pii_relay.py --config "$env:DEPLOY_PARAMS_FILE" --stage websocket
python -I -B scripts/deployment/deploy_pii_relay.py --config "$env:DEPLOY_PARAMS_FILE" --stage websocket --execute
```

```sh
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage websocket
python3 -I -B scripts/deployment/deploy_pii_relay.py --config "$DEPLOY_PARAMS_FILE" --stage websocket --execute
```

配備後の設定確認と実通信の確認は分けて記録する。

- 既存の公開入口 `GET /models/openai/v1/responses` で WebSocket に接続し、HTTP 101 と最初の推論応答を確認する。無効な認証では接続できないことも確認する。
- `store=false` で同一接続の直前の応答 ID を `previous_response_id` に指定し、追加質問とツール結果が検査されることを確認する。接続を切り、古い ID が参照できない場合は、クライアントが旧 ID なしで再送した文脈にも検査が適用されることを確認する。
- 割り込み後に同じ ID で正常完了が明示された場合は、その ID で差分送信を続けられることを確認する。再接続後は文脈を再送した次の要求から、新しい接続の直前 ID で差分送信に戻ることを確認する。
- [合成画像による再送試験](../testing/model-gateway-tests.md#responses-の入力画像と再送)では、通常画像が累計 50 枚に達した後、差分に 1 枚追加する。中継の終了ログで `detail=image_history_refresh` を確認し、文脈全体の再送後に新しい応答 ID で差分送信を再開できることを確認する。
- 監査記録を接続 ID と推論ごとの監査 ID で照合する。入力、応答、イベントの順序と欠落を確認し、音声 WebSocket の本文が含まれないことも確認する。[通信経路と受入条件](../reference/architecture/responses-websocket-and-pii.md)
- 独立した試験接続で応答終端前に切断し、`responses_ws_interrupted` と方向別の採取状態を確認する。通信中断だけで `audit_loss` が発生しないこと、通常完了後の切断を中断に数えないことを[監査原本と照合する](../operations/gateway-audit-investigation.md#responses-websocket-の判定)。キュー飽和と中断が併発した場合の通知はローカルの合成試験で確認する。

開通を取り消す場合や権限を縮小する場合は、[停止と復旧の手順](../operations/deployment.md#pii-専用中継と-responses-websocket-を切り替える)に従い、`--stage websocket-stop` で新規接続を先に閉じる。既存接続の終了と HTTP/SSE の動作を確認してから、対象の権限を変更する。

<a id="responses-catalog"></a>

### 6-4. 実通信の確認後にカタログを同期する

**初回構築では[第16章](16-deploy-portal.md)で Portal 本体を配備してから同期する。** 配備済みの環境では、手順 6-3 の受入後に進む。同期処理は既存の Broker と Portal の設定を照合するため、基盤の初期イメージだけの段階では実行しない。

[Responses の一覧を同期する手順](../operations/foundry.md#responsesの一覧を同期する)に従い、計画を確認してから反映する。Codex 向けの `prefer_websockets` とクライアント側の WebSocket 設定を確認し、実際の接続方式を[第18章](18-verify-deployment.md#入力マスキング)で照合する。
