# 05. azd upで共用基盤を構築する

前：[04. 構築パラメーター](04-params.md) · [README](../../README.md) · 次：[06. ハブ＆スポーク（任意）](06-hub-spoke.md) · [07. SQLユーザーの準備](07-sql-bootstrap.md)

第04章で検査したparamsを使って、`azd up` で共用基盤を作ります。作成対象にはネットワーク、APIM、Portal用の初期Container App、Portal・Broker用のDB、各用途のマネージドIDが含まれます。`azd provision` でも同じ工程を実行できます。

この章の`azd up`から基盤リソースの作成と課金が始まります。事前準備で別途作成した公開DNS等の費用は[第02章](02-public-dns.md)で確認します。 [費用の目安](../../README.md#費用を確認する) · [構成と設定項目](../reference/configuration/config-options.md)

## 5-1. 実行フォルダと入力を確認する

第01章でcloneしたリポジトリのルート（`azure.yaml`のあるフォルダ）で操作します。新しいターミナルを使う場合は、自社の設定表から第1章の`DEPLOY_*`変数を設定し直してください。

Firewall CA 用の `/27` はVNetの空き範囲から自動で割り当てます。IP計画で配置先を固定する場合は、下の検査を実行する前に、その範囲を指定してください。 [Firewall CA用サブネットの任意指定](../reference/architecture/firewall-ca-lifecycle.md#初回発行)

企業ポリシーにより初回構築から中央DNS・集約出口・ハブ接続が必要な場合は、`azd up` の前にネットワーク担当者と構築方法を確認します。構築中にAzure DNS、ACME、非公開ACR、Key Vaultへ到達できる経路を確保します。 [基盤の通信要件](../reference/architecture/network-communication-requirements.md)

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

`valid: true` と、出力された5つのリソースグループ名が構築対象の環境名・製品名に対応していることを確認します。続けて、第04章で記入したDNS用サブスクリプション、検証専用ゾーン、UAMIとCNAMEの宛先を控えと照合します。 [DNSの入力項目](04-params.md#証明書検証の公開dns設定)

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

構築の `preprovision` は、Azure CLI のテナントとサブスクリプションを照合し、配備に必要なリソースプロバイダーを確認・登録します。本文監査で使う `Microsoft.EventHub` も対象です。登録中のものは完了を待ちます。

プロバイダー登録だけを先に実行する場合は、次のコマンドでフックと同じ登録処理を呼びます。ローカルの params から環境名・サブスクリプション ID・テナント ID を読み、通常構築と同じ環境ロックを使います。登録要求を送ったプロバイダーと、登録済みであることを確認した一覧が JSON で出力されます。

```sh
python3 scripts/deployment/lifecycle.py register-providers --config "$DEPLOY_PARAMS_FILE"
```

次の読取検査は任意です。同じ設定で、現在の利用枠とVMイメージ・モデルの提供を確認します。

```sh
python3 scripts/deployment/lifecycle.py capacity
```

結果は `.local/<environment>/state/capacity.json` です。Foundry の新規配備では、指定リージョンで一般提供（GA）版がある SKU を `DataZoneStandard`、`GlobalStandard`、`Standard` の順で選び、その SKU で提供されている最新の GA 版を使います。選んだ版・SKU の最小容量、クォータの残り、配備可能量を確認します。カタログを全件確認して該当する GA 版がないモデルは、`models` に `action: skip` と理由を記録します。カタログを取得できない場合、GA や版の順序を判定できない場合、選んだ版・SKU のクォータや容量が不足する場合は、`issues` に理由を記録して検査を停止します。構築時は必要なリソースプロバイダーを登録してからこの検査を実行します。 [Foundryの容量とクォータ](../reference/configuration/capacity/foundry.md)

管理VMでホスト暗号化を使う標準構成では、`preprovision` が機能 `Microsoft.Compute/EncryptionAtHost` の登録とComputeプロバイダーへの反映も確認します。合計30分の待機を超えた場合や権限不足で止まった場合は、対象サブスクリプションの登録状態を確認します。

`verified` は、調べたモデル・VMイメージ・利用枠の範囲で確認が完了したことを示します。実際の配備結果は5-5で確認します。

## 5-4. azd upを実行する

公開済みの Firewall CA worker イメージの SHA-256 ダイジェストを確認し、配備シェルの `EGAKUMI_FIREWALL_CA_IMAGE` に設定します。`azd up` はイメージを使って、Azure Firewall と Application Gateway の配備前にルート CA と初回の中間 CA を発行し、定期更新用の Job も構成します。 [Firewall CA worker 公開ワークフロー](../../.github/workflows/firewall-ca-image.yml) · [配置と構築順序](../reference/architecture/firewall-ca-lifecycle.md)

```sh
export EGAKUMI_FIREWALL_CA_IMAGE='ghcr.io/hrkd83/egakumi-firewall-ca@sha256:<公開ワークフローのダイジェスト>'
```

基盤構築担当者がDNS用サブスクリプションのゾーン一覧とチャレンジ用CNAMEを読み取れること、公開ゾーンのAエイリアスを設定・読み戻しできること、証明書用のACA Jobに既存のUAMIを割り当てられることを確認します。UAMIの割り当てに使える組み込みロールは `Managed Identity Operator` です。`azd up` はゾーンとCNAMEを読み戻し、不足や不一致があれば構築前に停止します。 [DNSの照合結果](02-public-dns.md) · [UAMIの確認結果](03-dns-identity.md)

監視通知先にAzureから確認メールが届いたら、構築中でも送信から30分以内にリンクとOTPで確認します。異常通知の `ag-<stem>-ops` と証明書の正常通知の `ag-<stem>-cert` が対象です。期限切れの場合はAzureポータルの対象Action Groupの「概要」→「通知」→「再送信」を使います。 [証明書Jobの正常通知](../operations/secrets-and-certificates.md#証明書-job-の正常通知を確認する)

```sh
azd up --environment "$DEPLOY_ENVIRONMENT"
echo "終了コード: $?"
```

管理VMのSSH鍵は有効な既存鍵を再利用し、公開鍵と秘密鍵が両方ない場合は `.local/<environment>/secrets/` に生成します。初回作成時のローカル認証用パスワードも自動生成して同じ `secrets/` に保護保存します。実行の証跡は、資格情報を含めず同じ環境の `evidence/` に保存します。 [管理VMのローカル認証と復旧](../operations/management-vm-access.md#serial-consoleのローカル認証を準備する)

## 5-5. 基盤構築の完了を確認する

1. 基盤構築コマンドの終了コードが `0` であることと、今回の `postprovision` の成功を確認します。
2. 今回更新された `.local/<environment>/state/latest.json` を開き、5つのリソースグループ、APIM、App Gateway、Foundry 4つとDocument Intelligence専用リソースを対象環境と照合します。`foundryLanguage`、`foundryAudio`、`foundryCreative`、`foundryWorkflow`、`documentIntelligence` の対応を確認し、`proj-<stem>` はlanguage用Foundryの配下で確認します。 [Foundryとプロジェクトの配置](../operations/foundry.md#foundryとプロジェクトの配置) · [リソース名と論理キー](../reference/configuration/capacity/foundry.md)
3. `state/latest.json` の `outputs.gatewayFoundation.graphOboIdentity`、`outputs.gatewayFoundation.credentialOidcIdentity`、`outputs.portal.authIdentity` にある `id`（Resource ID）、`clientId`、`principalId` を、共通テナントの対応するユーザー割り当てマネージドIDと照合します。
4. `state/public-dns.json` で、Gateway・Portal用Aエイリアスが対象のApp GatewayのPublic IPに接続されたことを確認します。`postprovision` は両公開名のTLS証明書を確認してから、各公開名と最も長く一致するAzure公開DNSゾーンにAエイリアスを登録します。既存レコードのTTL・メタデータは保持し、別の接続先や同名CNAMEと競合した場合は停止します。
5. Portal用のContainer AppにMicrosoftのQuickstartイメージが配備されたことを確認します。初期イメージの段階では、App GatewayのPortalバックエンドが異常と表示されることがあります。
6. Azureポータルで監視通知先の確認状態を確認してテスト通知を送り、受信箱への到達を確認します。ARMの `status: Enabled` と、受信先の確認・テスト通知の受信結果を区別します。

`state/latest.json` の `foundryModels` で、配備後に読み戻して確認したモデルの配備名・版・SKU を確認します。`skippedFoundryModels` には未提供のモデルと理由が入ります。`capacity.json` は事前検査時点の計画です。

### 本文監査の初回構築

1. 空の環境で `azd up` を実行すると、最初に監視リソースとプラットフォーム監査Storageが作成されます。Captureの作成時には、Azure配備に使う本人またはサービスプリンシパルへ、そのStorageアカウントに限って **Storage Blob Data Owner** を一時付与します。権限不足の案内が出たときは、Azureポータルで対象を確認して付与し、反映後に同じ環境で `azd up` を再開します。 [Captureの配備者に必要な権限](https://learn.microsoft.com/en-us/azure/event-hubs/event-hubs-capture-overview#azure-storage-account-as-a-destination)
2. コマンドの完了後、`state/latest.json` の `payloadAuditBootstrap` に中継と索引Jobの配備結果があること、App Gatewayが監査中継の実プローブを `Healthy` と確認してから公開DNSを登録したことを確認し、一時付与したロールを回収します。

## 失敗した場合

エラーが出た段階・配備名・エラーコード・correlation IDを控え、秘密値を含めず原因を確認します。失敗した配備やAzure側の利用制限は、同じコマンドを繰り返す前に対象工程の配備状態を確認します。既存モデルの更新失敗では、旧モデルが稼働している可能性もあるため、状態だけで自動削除しません。

失敗した工程の終了コードを確認し、原因を修正してから次の工程へ進みます。作成済みの基盤と記録を保持し、基盤で失敗した場合は同じ環境の入力で`azd up`を再試行します。

APIMのドメイン配備でAzureの操作が進行中なら、その操作の完了を待ちます。公開TLSの発行や非公開ACRへの到達性で停止した場合は、証明書用Jobの記録を確認します。 [APIMの更新仕様](https://learn.microsoft.com/azure/api-management/configure-custom-domain) · [証明書用Jobの再開条件](../operations/certificate-jobs.md)

### Firewall CA の定期更新の配備を再開する

コア、Application Gateway、公開 DNS の構築後に定期 Job の配備だけ失敗した場合は、原因を解消し、同じイメージと構築環境を選択して次を実行します。

```sh
python3 -B scripts/deployment/lifecycle.py finish-firewall-ca --config "$DEPLOY_PARAMS_FILE"
```

完了確認後、企業ハブを接続する場合は[第06章](06-hub-spoke.md)、独立VNetの場合は[第07章](07-sql-bootstrap.md)へ進みます。
