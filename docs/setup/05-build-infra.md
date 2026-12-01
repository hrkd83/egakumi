# 05. azd upで共用基盤を構築する

前：[04. 構築パラメーター](04-params.md) · [README](../../README.md) · 次：[06. ハブ＆スポーク（任意）](06-hub-spoke.md) · [07. SQLユーザーの準備](07-sql-bootstrap.md)

[公開DNS](02-public-dns.md)と環境別paramsを使い、`azd up`で共用基盤を作ります。`azd provision`でも同じ工程を実行できます。基盤はAPIM本体、Portal用の仮Container App、Portal・Broker用のDB、Gateway OBO・Credential本人確認・Portal認証の専用マネージドIDを準備します。Entraアプリは第08〜11章で登録し、第12〜13章でAPIMのプロバイダー準備と信頼設定を完了します。GatewayとPortal本体は第14〜15章で配備します。

この章の`azd up`から基盤リソースの作成と課金が始まります。事前準備で別途作成した公開DNS等の費用は[第02章](02-public-dns.md)で確認します。 [費用の目安](../../README.md#費用を確認する) · [構成と設定項目](../reference/configuration/config-options.md)

## 5-1. 実行フォルダと入力を確認する

第01章でcloneしたリポジトリのルート（`azure.yaml`のあるフォルダ）で操作します。新しいターミナルを使う場合は、自社の設定表から第1章の`DEPLOY_*`変数を設定し直してください。

```sh
cd '<任意のクローン先ディレクトリ>'
umask 077
export DEPLOY_LOCAL_DIRECTORY="$(pwd)/.local/${DEPLOY_ENVIRONMENT}"
export DEPLOY_PARAMS_FILE="$DEPLOY_LOCAL_DIRECTORY/params.local.json"
export WORKFORCE_CONFIG="$DEPLOY_PARAMS_FILE"
export BICEP_CLI="${BICEP_CLI:-${AZURE_CONFIG_DIR:-$HOME/.azure}/bin/bicep}"

git status --short --branch
python3 scripts/deployment/lifecycle.py validate
```

`valid: true`、導出された5RG、公開APIの設定状態を確認します。`WORKFORCE_CONFIG`は基盤構築・撤去が読むparamsの入口です。個人用・過去試験用の`.local/<environment>/state/`内の合成設定や、他人のID・URLを含む設定を使いません。

paramsの`services.apimInstanceId`は第1章の初回prepareが公開マーカー`<AUTO_GENERATED_APIM_INSTANCE_ID>`を6文字IDへ置換して保存した値を使います。構築や途中再開で識別子を生成し直すことはありません。撤去後の新規構築は[新しいAPIM識別子を準備](../operations/teardown.md#撤去後に新しく構築する)してから、この章を進めます。

基盤の初回入力には、Gateway・Portalの公開FQDNと、共通テナントのSQL管理者グループのObject ID・表示名を設定します。

第01章で作成した環境別paramsを使います。`secrets/`・`state/`・`generated/`は同じ`.local/<environment>/`の下に置き、`.azure/`はazdだけが管理します。第02章と第03章で確認したDNS用Subscription ID、検証専用ゾーンとUAMIのリソースID、チャレンジ用CNAMEの宛先2件を[第04章](04-params.md#証明書検証の公開dns設定)で記入します。

## 5-2. Azure CLIとazdの両方へログインする

```sh
az login --tenant "$DEPLOY_TENANT_ID"
az account set --subscription "$DEPLOY_SUBSCRIPTION_ID"
az account show --query '{subscriptionId:id,tenantId:tenantId}' -o json

azd auth login --tenant-id "$DEPLOY_TENANT_ID"
azd auth login --check-status
```

`az` と `azd` の両方に同じ配備者アカウントでログインし、Tenant／Subscriptionがparamsと一致することを確認します。Event Hubs Captureを作成する際に必要な監査Storageの権限は `az` にログインした配備者を対象に確認し、実際の構築では `azd` の認証情報を使います。`DEPLOY_LOCATION`はネットワーク等の配置先で、Foundryの配置先はparamsの別項目です。

## 5-3. azd環境を作る

初めて使うcloneで、新しいazd環境を作成します。azd環境名はparamsの`environmentName`と同じ値にします。

```sh
azd env new "$DEPLOY_ENVIRONMENT"
azd env set AZURE_TENANT_ID "$DEPLOY_TENANT_ID"
azd env set AZURE_SUBSCRIPTION_ID "$DEPLOY_SUBSCRIPTION_ID"
azd env set AZURE_LOCATION "$DEPLOY_LOCATION"
```

同じcloneの作業を再開する場合は、既存環境を確認して`azd env select "$DEPLOY_ENVIRONMENT"`を使います。別環境の値を上書きしません。選択と入力は`.azure/`へ保存されますが、ローカルparams・secretの代わりにはなりません。

### 資源を作らずに追加確認する場合

構築の `preprovision` は、Azure CLI のテナントとサブスクリプションを照合し、監視やネットワークの配備前に必要なリソースプロバイダーを確認・登録します。本文監査で使う `Microsoft.EventHub` も対象です。登録済みのプロバイダーは読取のみ、登録中のものは完了を待機します。ホスト暗号化が有効な構成では、続けて `EncryptionAtHost` の登録を確認します。

プロバイダー登録だけを先に実行する場合は、次のコマンドでフックと同じ登録処理を呼びます。ローカルの params から環境名・サブスクリプション ID・テナント ID を読み、通常構築と同じ環境ロックを使います。登録要求を送ったプロバイダーと、登録済みであることを確認した一覧が JSON で出力されます。

```sh
python3 scripts/deployment/lifecycle.py register-providers --config "$DEPLOY_PARAMS_FILE"
```

次の読取検査は任意です。同じ設定で、現在の利用枠とVMイメージ・モデルの提供を確認します。

```sh
python3 scripts/deployment/lifecycle.py capacity
```

結果は`.local/<environment>/state/capacity.json`です。Foundryはモデル・版・SKUごとに新規配備の最小容量を確認し、そのサブスクリプションの利用枠と配備可能量に照合します。モデルやVMの提供・クォータ不足、読取不能はその理由を確認します。新規Subscriptionで必要RPが未登録の場合も、読取検査が失敗することがあります。構築者の登録権限を確認してください。構築時は必要RPを登録してから内部の検査を進めます。 [Foundryの容量とクォータ](../reference/configuration/capacity/foundry.md)

`management.encryptionAtHost=true`の場合は、`preprovision`で`Microsoft.Compute/EncryptionAtHost`の登録も確認します。未登録なら自動登録し、登録中なら重ねて要求せず待機します。機能登録済みの場合もCompute RPを再登録し、前回の中断などで反映が未完了でも確認してから構築へ進みます。機能登録とRP反映の待機上限は合計30分です。権限不足、未対応の状態、待機超過では構築を停止します。`false`の場合は機能の読取・登録を行いません。`validate`・`capacity`コマンドはこの登録処理を実行しません。

検査の`verified`は、読めた範囲で既知の制限がなかったという結果です。実配備時のサービス容量やMicrosoft側のモデル利用制限まで保証しません。Claudeはazdの構築対象外で、専用のモデル配備・Marketplace確認・RP登録の実装はありません。構築後にGUIで手動追加します。

## 5-4. azd upを実行する

既存の VNet 内に Firewall CA 用の /27 を1つ確保します。空き範囲があれば自動で割り当てます。IP 計画で指定する場合は第04章で `network.subnetPrefixes.firewallCa` を設定します。Azure Firewall と Application Gateway を作る前に、同じ `azd up` がルート CA と中間 A を発行します。 [配置と構築順序](../reference/architecture/firewall-ca-lifecycle.md)

第05章の事前確認として、公開済みの Firewall CA worker イメージの SHA-256 ダイジェストを確認します。リポジトリの [Firewall CA worker 公開ワークフロー](../../.github/workflows/firewall-ca-image.yml) の実行結果に表示された値を、配備シェルの `EGAKUMI_FIREWALL_CA_IMAGE` に設定します。イメージは既定ブランチのレビュー済み資材から作ります。初回リリースでは GitHub Packages の公開範囲を Public に設定し、発行されたダイジェストを認証なしで取得できることを確認します。初回発行と Job の構成は以下の `azd up` に含まれます。

```sh
export EGAKUMI_FIREWALL_CA_IMAGE='ghcr.io/hrkd83/egakumi-firewall-ca@sha256:<公開ワークフローのダイジェスト>'
```

```sh
azd up --environment "$DEPLOY_ENVIRONMENT"
echo "終了コード: $?"
```

初回は次の項目を確認します。

1. **端末の検査**：ツール・PowerShell依存と、params／環境の整合を確認。
2. **Azure DNSの確認**。DNS用Subscription、検証専用ゾーン、UAMI、CNAMEの宛先の入力を検査する。構築実行者の権限でDNS用Subscriptionのゾーン一覧とチャレンジ用CNAMEを読み取って照合し、不足や不一致があれば構築前に停止する。
3. **SSH鍵**：公開鍵・秘密鍵が両方ない場合だけ、`.local/<environment>/secrets/` へ管理VM用の鍵対を生成。有効な既存鍵は再利用し、秘密鍵はAzureへ送らない。

基盤配備の直前には、所有RGと管理VMの正確なGET結果を確認します。VMが未作成の404の場合だけ、`management.adminUsername`のローカル認証用パスワードを生成し、`.local/<environment>/secrets/management-serial-credential.json`へ保護保存します。元の404・生成世代・基盤の配備への引き渡しの証跡は`.local/<environment>/state/management-serial-initialization.json`へ先に保存し、基盤には非秘密の内部世代だけを渡します。公開params/configにパスワードや作成フラグを追加せず、OSProfileへパスワードを渡しません。

基盤構築の成功後に、元の世代を持つ配備出力とVM UUID・SAMI・tenantを照合して保護記録へ確定し、公開Managed Run Command資材の名前付き`protectedParameters`だけへ元のパスワードを渡します。guestはSSHの有効設定を確認し、初期ローカル認証とlogin PAMの確認後だけ完了を記録します。SSHのパスワード認証無効と鍵認証は維持します。部分失敗でVMだけ作成済みの場合も、元の基盤の配備入力とmanagement子配備の同世代・VM出力を照合するまで秘密を読みません。初期化要求が不明になった後の回復は、パスワードを再設定せず、元の資格情報によるPAM認証を最大1回だけ行います。元の初期作成証跡がない既存VMは、この秘密ファイルを読まず、既存パスワードも変更しません。

これはSerial Console用のローカル認証準備です。PAM認証には認証ログやロックアウトへの影響があり、完了記録は実Serial接続の成功を示しません。Managed Run Commandの保護設定やrootプロセスのメモリー等に値が残り得るため、保持がゼロとは扱いません。実ログインの成功は[管理VMの保守手順](../operations/management-vm-access.md#serial-consoleのローカル認証を準備する)で別に確認します。

事前チェックは、配備先の一致、必要な秘密情報、追加配備の容量、監査データの保持保護、既存の通信・証明書・稼働アプリの維持を確認します。Azureの応答にある読取メタデータや空の既定値は、実際の設定に影響する項目と分けて扱います。

構築前に[第02章](02-public-dns.md)でNS委任とCNAMEを外部から照会し、[第03章](03-dns-identity.md)でUAMIの有効な権限を確認します。Azure管理APIの読み戻しはAzure側の登録確認に使い、証明書発行の成功は公開TLS Jobで確認します。DNS用ID・権限の変更は[運用手順](../operations/secrets-and-certificates.md#dns用マネージドidと権限を更新する)を参照してください。

### 入力が保存される場所

| 入力 | 対話直後 | 構築後・運用中 |
| --- | --- | --- |
| DNSの参照 | paramsの`certificate.azureDnsSubscriptionId`、`certificate.azureDnsValidationZoneResourceId`、`certificate.azureDnsManagedIdentityResourceId`、`certificate.azureDnsChallengeAliases` | 証明書用ACA Jobが検証専用ゾーンのリソースIDとCNAME宛先から対象TXTを指定し、DNS用UAMIで操作 |
| Firewallの公開ルートCA証明書 | `secrets/firewall-root-ca.cer` | 事前配置した証明書をApp Gatewayのバックエンド検証に使用 |
| 管理VMのSSH秘密鍵 | 端末のsecrets内 | 端末だけで保持。公開鍵だけをVMへ設定 |
| 初期管理VMのローカル認証パスワード | `.local/<environment>/secrets/management-serial-credential.json`へ自動生成・保護保存 | 初回のsecure入力だけで設定。配備成功後にVM個体へ結び付け、既存VMの更新では上書きしない |
| azdへの一時配備入力 | `.local/<environment>/generated/main.parameters.json`へ保護保存 | 基盤の後処理で回収。再試行には元のparams・secret・stateを使う |

証明書とACMEの更新状態はKey Vaultへ保管します。Azure DNSはUAMIで認証します。

秘密値はparams／config、チャット、Gitへ入力しません。入力した秘密値はKey Vaultだけへ保存される構成ではなく、再実行のために端末の環境別領域にも残ることを理解して管理します。証跡は同じ環境の`evidence/`へ保存し、`.local/`・`.azure/`を公開用のZIP・画像・ログへ含めません。環境名・Tenant／Subscription・stateの対応を実行前に照合し、同じcheckoutの別環境を同時に構築・更新・撤去しません。

`preprovision`は生成JSONを保護保存し、その相対パスだけをazd環境の`EGAKUMI_ARM_PARAMETERS_FILE`へ設定します。公開の`infra/main.bicepparam`をazdがhook後と配備直前に評価して、JSONの値を配備パラメーターへ渡します。秘密値を公開テンプレートへ埋め込んだり、azdの`.env`へ設定したりする必要はありません。通常はこの受渡しを手作業で設定しません。

## 5-5. 基盤構築の完了を確認する

1. 基盤構築コマンドの終了コードが`0`であることと、今回の`postprovision`の成功を確認します。
2. 今回更新された`.local/<environment>/state/latest.json`で、5つのリソースグループ、APIM、App Gateway、Foundry 4つとDocument Intelligence専用リソースの出力を対象環境と照合します。`foundryLanguage`、`foundryAudio`、`foundryCreative`、`foundryWorkflow`、`documentIntelligence` の対応を確認し、`proj-<stem>` はlanguage用Foundryの配下で確認します。同じ環境の`state/public-dns.json`で、Gateway・Portal用Aエイリアスが対象のApp Gateway Public IPに接続されたことを確認します。 [Foundryとプロジェクトの配置](../operations/foundry.md#foundryとプロジェクトの配置) · [リソース名と論理キー](../reference/configuration/capacity/foundry.md)
3. 今回の`state/latest.json`で`outputs.gatewayFoundation.graphOboIdentity`、`outputs.gatewayFoundation.credentialOidcIdentity`、`outputs.portal.authIdentity`を確認します。それぞれの`id`（Resource ID）、`clientId`、`principalId`を、共通テナントの対応するユーザー割り当てマネージドIDと照合します。
4. Portal用のContainer AppにはMicrosoftのQuickstartイメージが載っています。この時点ではApp GatewayでPortalバックエンドが異常表示でも問題ありません。公開`/api/health`のHTTP 200は第15章のPortal本体配備後に確認します。

後続の章でも同じ環境のparams・stateを使います。企業ハブを接続する場合は[第06章](06-hub-spoke.md)、独立VNetの場合は[第07章](07-sql-bootstrap.md)へ進みます。

モデルの実処理能力を試験する前に、対象サブスクリプションの承認済みクォータに応じて必要な配備の容量を調整します。基盤を再実行した場合は、配備名・モデル・版・SKUが一致し正常と確認できた既存配備の容量を保持します。既存配備を照合できない場合は原因を確認してから再開します。 [配備容量の変更手順](../operations/foundry.md#容量だけを変更する)

### 本文監査の初回構築

1. 空の環境で `azd up` を実行すると、最初に監視リソースとプラットフォーム監査Storageが作成されます。Captureの作成時には、Azure配備に使う本人またはサービスプリンシパルへ、そのStorageアカウントに限って **Storage Blob Data Owner** を一時付与します。権限不足の案内が出たときは、Azure Portalで対象を確認して付与し、反映後に同じ環境で `azd up` を再開します。 [Captureの配備者に必要な権限](https://learn.microsoft.com/en-us/azure/event-hubs/event-hubs-capture-overview#azure-storage-account-as-a-destination)
2. コマンドの完了後、`state/latest.json` の `payloadAuditBootstrap` に中継と索引Jobの配備結果があること、App Gatewayが監査中継の実プローブを `Healthy` と確認してから公開DNSを登録したことを確認し、一時付与したロールを回収します。中継、Capture、索引JobはAzure側の用途別マネージドIDで稼働します。再度 `azd up` する場合も、Captureの更新には配備者へ同じ権限を一時付与します。
3. APIの個別配備後に、[監査の受入条件](../reference/audit/gateway-payload-audit-design.md#受入条件)に沿って通常HTTP、長時間SSE、拒否応答、索引と復元、欠落通知を合成データで確認します。確定した製品用の検査ワーカーは、後日別途配備する構成です。

### 基盤構築時の補足

空環境での証明書発行、非公開ACRの通信、途中再開の条件は [証明書用Job](../operations/certificate-jobs.md) を参照します。

管理VMの保守クライアントと担当者本人用のロール定義は基盤の資材で準備し、Gateway／Portalが後段で作成したApp・JobのIDを保護inventoryへ追加します。対象は構築出力から取得し、公開params/configによる作成フラグはありません。[管理VMからの保守操作](../operations/management-client.md#管理vmから保守データを取得する)で、監査Blob・保存ログ・ACAログ・App execの認可と実取得を確認してください。資材のローカル試験通過と、初期Azure配備・保守操作の実環境確認は別の結果です。

標準API正本を常用で読み込み、接続先は作成済み基盤の出力からメモリー内で解決します。公開paramsにAPI一覧の選択欄は設けず、内部配列も書き戻しません。標準APIに必要なWAFの経路・本文形式と監査ログ等の情報は基盤工程へ先に反映します。

`postprovision`は、App Gatewayが両公開名の証明書を配信することを確認してから、構築実行者の権限で公開ゾーンのGateway・Portal用Aエイリアスを対象環境のPublic IPリソースへ接続します。作成したAエイリアスは同じ環境の`state/public-dns.json`で照合します。

APIMのドメイン・基盤更新は15分以上かかる場合があります。Developerでは更新中の通信も一時中断し得ます。コマンドを再起動せず、同じ更新の完了を待ちます。[Microsoftの更新仕様](https://learn.microsoft.com/azure/api-management/configure-custom-domain)

Azure管理の公開IPを使っていた既存APIMに専用の管理用Public IPを割り当てると、APIMのIPアドレスが変わる場合があります。再配備完了後にApp Gatewayのバックエンド正常性とGatewayのHTTPS応答を確認します。 [APIMのIPアドレスの変更条件](https://learn.microsoft.com/azure/api-management/api-management-howto-ip-addresses#changes-to-ip-addresses)

監視通知先の初回登録では、異常通知の `ag-<stem>-ops` と証明書の正常通知の `ag-<stem>-cert` を確認します。Azureから確認メールが届いたら、**送信から30分以内**にリンクとOTPで確認します。構築完了を待たずに行ってください。OTPは端末・paramsへ入力しません。期限切れならAzure Portalの対象Action Groupの「概要」→「通知」→「再送信」を使い、確認済み状態とテスト通知の実受信を別々に確認します。 [証明書 Job の正常通知](../operations/secrets-and-certificates.md#証明書-job-の正常通知を確認する)

ARMのemail receiverの`status: Enabled`は、メールアドレスの確認完了を示す値ではありません。Azure Portalで受信先の確認状態を確認してからテスト通知を送り、要求の受付・Azureの送信完了・受信箱への実到達を区別してください。受付に失敗した要求を、送信済みとして案内しません。

## 失敗した場合

エラーが出た段階・配備名・エラーコード・correlation IDを控え、秘密値を含めず原因を確認します。失敗した配備やAzure側の利用制限は、同じコマンドを繰り返す前に対象工程の配備状態を確認します。既存モデルの更新失敗では、旧モデルが稼働している可能性もあるため、状態だけで自動削除しません。

失敗した工程の終了コードを確認し、原因を修正してから次の工程へ進みます。作成済みの基盤と記録を保持し、基盤で失敗した場合は同じ環境の入力で`azd up`を再試行します。

構築後にAzureポータルで公開入口を絞った環境では、固定NSG規則の差分を検出して基盤配備前に停止します。再配備が必要な場合は、先に運用担当者と手動変更の扱いを確認します。 [公開入口の制限](../operations/network-security-groups.md#構築後に公開入口を絞る)

途中まで作成された資源にも費用が発生します。撤去する場合は[同じparamsでのdownとstate不足時の扱い](../operations/README.md)へ進みます。構築したcloneの`.azure/`・`.local/<environment>/state/`と設定を消してから撤去を始めないでください。

### Firewall CA の定期更新の配備を再開する

コア、Application Gateway、公開 DNS の構築後に定期 Job の配備だけ失敗した場合は、原因を解消し、同じイメージと構築環境を選択して次を実行します。

```sh
python3 -B scripts/deployment/lifecycle.py finish-firewall-ca --config "$DEPLOY_PARAMS_FILE"
```
