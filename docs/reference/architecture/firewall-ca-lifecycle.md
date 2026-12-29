# Firewall の TLS 検査用 CA

環境ごとに5個の Key Vault を作成します。`<stem>` は `<環境名>-<製品名>` です。名前には Azure 全体での一意性が必要です。競合時は構築を停止します。 [Key Vault の命名制約](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/resource-name-rules#microsoftkeyvault)

| Key Vault | 保管するもの |
| --- | --- |
| `kv-<stem>-app` | アプリ用の秘密情報 |
| `kv-<stem>-api` | APIM の Named Value が参照する秘密情報 |
| `kv-<stem>-tls` | Application Gateway が公開リスナーに使う TLS 証明書 |
| `kv-<stem>-rca` | Firewall の検査用ルートの非エクスポート RSA 署名鍵 |
| `kv-<stem>-ica` | Firewall の検査用中間 CA とバージョン付き PFX |

## 初回発行

[第05章の azd up](../../setup/05-build-infra.md) は、既存5種のリソースグループに共通ネットワークと依存リソースを先に用意し、初回 Job がルート鍵と中間 CA を発行してから Firewall と Application Gateway を構成します。初回 Job・その署名用アクセス・一時マネージド ID は完了後に回収します。

初回 Job を起動する前に、ワーカー用 NSG とルート・中間 CA 用 Key Vault に診断設定 `core-audit` を作成します。NSG の `NetworkSecurityGroupEvent` と `NetworkSecurityGroupRuleCounter`、両 Key Vault の `AuditEvent` を、この環境の `log-<stem>` だけに送ります。 [第06章の診断設定の確認](../../setup/06-verify-infra.md#firewall-ca-の診断設定を確認する)

Firewall CA worker を更新する際は、メンテナーが `main` で **Publish Firewall CA worker** を実行します。成功した実行の Summary に表示される SHA-256 ダイジェストを確認し、GitHub Container Registry から公開イメージを取得できることを確認してから、構築資材のイメージ参照を更新します。 [公開ワークフロー](../../../.github/workflows/firewall-ca-image.yml) · [イメージ参照の定義](../../../scripts/deployment/firewall_ca.py)

| リソースグループ | 配置と名前 |
| --- | --- |
| `rg-<stem>-svc` | `kv-<stem>-rca` と `kv-<stem>-ica`、`cae-<stem>-firewall-ca`、`caj-<stem>-ca-bootstrap`／`-scheduler`／`-issuer`／`-applier`。既存の共通 ACR と証明書用 Storage Account を使い、Blob コンテナー `firewall-ca` と `renew-requests` で状態と依頼を分離する |
| `rg-<stem>-id` | `id-<stem>-firewall-ca`、`id-<stem>-ca-bootstrap`／`-scheduler`／`-issuer`／`-applier`。イメージの取得にはプラットフォームが既存の証明書用プル ID を使う |
| `rg-<stem>-monitor` | `log-<stem>` に結果を記録し、[Azure Monitor](../../operations/azure-monitor.md)で実行失敗、日次結果の未着、期限の接近を知らせる |
| `rg-<stem>-nw` | 既存 VNet の `inspection`、`nsg-<stem>-inspection`、`rt-<stem>-inspection`、`ng-<stem>-firewall-ca`、送信用 `pip-<stem>-firewall-ca-egress`。既存の `pep` に `pep-<stem>-kv-rca` と `pep-<stem>-kv-ica` を追加する |

Job 名が31文字を超える場合は該当名の `-ca` を省きます。専用 ACA 環境のインフラは Azure が管理するリソースグループに作成され、撤去時は ACA 環境と関連付けて確認します。 [Azure が管理するリソース](https://learn.microsoft.com/en-us/azure/container-apps/custom-virtual-networks#managed-resources)

`FirewallCaJobSubnet` は既存 VNet の空き範囲から /27 を選びます。IP 計画で位置を指定する場合は構築時に `network.subnetPrefixes.inspection` に入力します。定期更新はその入力ファイルを参照しません。 [Container Apps の専用サブネット](https://learn.microsoft.com/en-us/azure/container-apps/networking)

| 証明書 | Key Vault 上の名前 | Subject | プロファイル |
| --- | --- | --- | --- |
| ルート CA | 署名鍵名 `firewall-inspection-root-ca` | `CN=Firewall Inspection Root CA` | RSA 4096、critical `CA:TRUE, pathLen=2`、critical `KeyCertSign`、自己署名 |
| 中間 CA A | `firewall-inspection-ca-a` | `CN=Firewall Inspection CA A` | RSA 4096、critical `CA:TRUE, pathLen=1`、critical `KeyCertSign`、上のルートで署名 |
| 中間 CA B | `firewall-inspection-ca-b` | `CN=Firewall Inspection CA B` | RSA 4096、critical `CA:TRUE, pathLen=1`、critical `KeyCertSign`、上のルートで署名 |

ルート公開証明書、鍵のバージョン、選択中・発行済みのスロット、切り替えの途中状態は専用のプライベート Blob に保持します。初回の公開証明書と参照は Azure の配備記録にも保持します。コア構築は Firewall Policy に A の名前とバージョン付き Secret URI を設定し、Application Gateway にルート公開証明書を設定します。再配備では既存 Policy の親リソースを書き換えず、CA の切り替え権限を専用 Job に集約します。
再配備の準備時と公開入口の配備要求の直前に、稼働中の Application Gateway が信頼する単一のルートと、API・Portal 両方の HTTPS 設定がそのルートを参照することを確認し、現在の公開証明書を引き継ぎます。移行中で新旧2件が存在する場合、Gateway が更新中の場合、所有や参照を確認できない場合は再配備を止めます。

## 定期更新

新しく発行する中間 CA の期限は発行時刻から730日後です。署名に使うルート CA は中間 CA より1秒以上長く有効である必要があります。新規の証明書署名要求（CSR）を作る前と実際の署名時にこれを確認し、期間を確保できなければ発行を止めます。稼働中の証明書の期限は変えません。既に発行された候補を新たに適用し始める際には、従来どおり残り365日以上を求めます。進行中の切り替えや切り戻しは、対象の版と現在の有効性を確認して再開します。

1. 日次のスケジューラー Job がルート CA と中間 CA の期限を個別に調べ、中間 CA の残りが90日以下で更新を依頼します。短サイクル検証を行う環境では、設定した更新間隔を過ぎた時点でも更新を依頼します。
2. 署名 Job は実際の Firewall Policy と Azure Blob の稼働中参照を確認します。A が稼働中なら B、B が稼働中なら A で Key Vault 内に新しい鍵と CSR を生成します。署名後に CSR と鍵の組、拡張、ルートへのチェーンを照合し、署名済み証明書を同じ中間 Vault 内で PFX に結合します。
3. 適用 Job は Firewall Policy の論理名とバージョン付き URI をまとめて候補へ切り替えます。プライベートの検査経路で新しく張った HTTPS 接続の証明書チェーンと Application Gateway のバックエンドの正常性を照合します。検証中は旧側の名前・バージョンを保持します。
4. 確認できた候補を Azure Blob の稼働中参照に記録します。検証に失敗したときは、対象設定が処理中に変わっておらず旧版が有効な場合に切り戻し、旧側の実通信を確認します。

A → B の例では `certificateAuthority.name` が `firewall-inspection-ca-b`、`certificateAuthority.keyVaultSecretId` が `https://<INTERMEDIATE_VAULT>.vault.azure.net/secrets/firewall-inspection-ca-b/<Bの新バージョン>` になります。次回は中間 CA に新しい鍵とバージョンを発行します。

### dev・stg の短サイクル検証

環境名と標準プロファイルの両方が `dev` の場合は3日、両方が `stg` の場合は7日を、短サイクル切り替えの最短間隔にします。環境の稼働中、日次 Job が継続して判定します。prod は残り90日以下で更新します。

発行時の証明書の有効期間、鍵の仕様、A/B 切り替え時の確認と切り戻しは通常更新の処理を使います。切り戻し後も環境別の間隔を置きます。開始済みの切り替えは、短サイクル設定を外した場合も結果を確認して確定または切り戻します。

隔離試験で1つの証明書名に新旧2バージョンを置くと、Firewall Policy が旧 URI を返していても、実際の TLS で新版が提示されました。別名 A/B を使った切り替えと切り戻しでは、試験中の新規・既存接続で通信断を観測しませんでした。異なる環境・トラフィック条件での切り替えと、無人 Job 全体の動作は実環境で別途確認します。 [Azure Firewall が求める中間 CA の条件](https://learn.microsoft.com/en-us/azure/firewall/premium-certificates#intermediate-ca-certificate-requirements)

## ルート CA の世代交代

**開発中の機能で、既定は無効です。** 構築資材の有効化には、対応イメージの公開とダイジェストの承認、対象環境の権限追加の承認が必要です。従来イメージのまま有効化すると構築を停止します。通常の中間 CA 更新とルート CA の世代交代は別々に判定します。短サイクル検証でもルート CA の更新開始日を早めません。

初回の署名鍵とルートの情報を含む `trust` は保持します。切り替え後は `activeRoot` が示す公開証明書、鍵のバージョン、証明書の SHA-256 を使います。更新の途中状態 `rootRotation` は中間 CA と同じ状態 Blob に記録し、署名 Job と適用 Job は同じ Blob リースを使用します。

ルート CA は標準で5年有効です。730日間有効な中間 CA を発行できる期限に対し、約180日、120日、60日の余裕を設け、全環境でルート CA の残り910日以下を自動更新の開始条件、850日以下を警告、790日以下を重大とします。判定は秒単位の有効期限で行います。

| 段階 | 遷移条件と処理 |
| --- | --- |
| `creating` → `key-created` | 署名 Job が有効な現行ルートの残り910日以下を確認します。中間 CA の発行に未着手の依頼は、短サイクル検証も含め新ルートでの発行にまとめます。既に開始した発行や切り替えは先に照合します。現在の Policy と稼働中の証明書を確認してから、同じ非エクスポート鍵名に新しいバージョンを作ります。送信前に作成開始を記録し、作成応答からバージョンを確定します。 |
| `issued` → `staged` | 確定した鍵の版で新しいルート CA を自己署名し、同じ版で非稼働スロットの中間 CA を発行します。適用 Job は署名鍵の公開部分と証明書チェーンの一致を独立に検証します。 |
| `installing` → `trusted` | Application Gateway の信頼先に新ルートを追加し、API と Portal の両バックエンドで新旧のルートを信頼する状態を確認します。旧ルートはまだ有効です。 |
| `observing` | Firewall Policy を切り替え、API と Portal の新規 HTTPS 接続、提示されたチェーン、両バックエンドの正常性を確認してから新世代を稼働中として記録します。 |
| `retiring` → `completed` | 切り替えから24時間以上経過し、日本時間で翌日以降かつ直近24時間以内に日次 Job が同じ新ルートと稼働中の中間 CA を確認した場合に進みます。実通信を確認し、Gateway の旧ルート信頼を外し、再確認して完了記録 `lastRootRotation` を残します。Vault 内の旧鍵版と旧証明書は削除しません。 |
| `reverting` → `rollback` → `restored` | 新しいチェーンを確認できず、安全に切り戻せる場合は旧 Policy と実通信を復元し、Gateway から新ルートの信頼を外します。更新は未完了です。自動再発行を停止し、原因調査を待ちます。 |

日次 Job の確認結果は依頼用 Blob に、新ルートの指紋、稼働中の中間 CA の Secret バージョン付き URI、確認時刻の組で記録します。確認結果の欠落や不一致があれば、新旧の信頼を保持します。

## Job と権限

| 実行主体 | 権限 |
| --- | --- |
| 日次スケジューラー | 対象 Firewall Policy、中間 CA の公開メタデータと状態の読取、専用の依頼 Blob への書込 |
| 署名 Job | ルート鍵1件の読取・署名、中間 Vault の Certificates Get・Create、対象 Firewall Policy の読取、状態 Blob の読取・書込 |
| 適用 Job | 中間 CA の公開メタデータ、対象 Firewall と Application Gateway の読取・バックエンド正常性の確認、対象 Firewall Policy の更新、状態 Blob の読取・書込 |
| Firewall 専用マネージド ID | 専用中間 Vault から PFX を取得するための Secrets Get・List |
| ACA イメージプル専用 ID | 共通 ACR のプル |

ルート CA の自動更新を有効にする場合は、次の権限を追加します。設定は[定期実行の資材](../../../infra/modules/firewall-ca/runtime.bicep)と[対象リソースごとの権限](../../../infra/modules/firewall-ca/core-control-plane.bicep)で確認できます。

- 署名 Job には専用ルート鍵名に限って新バージョンを作成する権限を追加します。
- 適用 Job には同じ鍵名の公開鍵読取、依頼用コンテナーの読取、対象 Application Gateway の書込を追加します。Gateway の更新で再指定する証明書用 ID の割り当てと、登録済みのサブネット、公開 IP、関連付け済みの自環境の WAF ポリシーへの参照・関連付けも対象です。

ルート鍵は非エクスポートですが、署名 Job の権限を不正利用されると、その鍵で署名される可能性があります。適用 Job の権限を不正利用されると、対象 Policy や書込を許可した Gateway の CA 以外の設定にも影響が及ぶ可能性があります。Azure RBAC では Firewall Policy や Application Gateway の書き込み対象をプロパティ単位に制限できません。Job の起動権限から実行構成を上書きできるため、スケジューラーに他の Job の起動権限は付けません。 [Container Apps Jobs](https://learn.microsoft.com/en-us/azure/container-apps/jobs) · [Firewall Policy の更新 API](https://learn.microsoft.com/en-us/rest/api/firewall/firewall-policies)

CA 用 Job の Azure API、Vault、Blob、ACR への経路は対象 Firewall の検査経路から独立させます。切り替え確認の HTTPS だけ、選択したプライベートバックエンドの固定パスへ対象 Firewall を経由させます。通常更新時の状態と操作は Azure にあり、運用担当者が構築端末の params を受け渡す必要はありません。 [運用時の確認](../../operations/secrets-and-certificates.md#firewallのtls検査用caを監視更新する)

[検査経路](../../../infra/modules/firewall-ca/probe.bicep)は API 側の監査中継のヘルスチェックまたは APIM の状態確認に加え、自動更新有効時には Portal の `/api/health` を対象にします。Portal の内部 IP だけを対象とする /32 の経路と TCP 443 の NSG 許可、検査対象のホスト名とパスを限定した Firewall の HTTPS 許可を使います。

合成応答による状態遷移の単体試験と Bicep のコンパイルを行っています。実環境での権限の有効性、Azure の更新処理、両経路での切り替え・切り戻し、翌日確認から旧信頼解除までの継続動作は別途検証が必要です。

## 共用リソースの境界

- **ACR** は共通の取得専用 ID を ACA のイメージ取得に使います。各ワーカーのコンテナー内にはその ID を公開しません。配備はダイジェスト付きイメージを指定します。インポート中だけ Azure 信頼済みサービス例外を有効にし、完了時と再開時に閉じたことを確認します。例外の有効範囲はレジストリ全体です。 [非公開 ACR へのインポート](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-import-images)
- **Storage** は共有キーと匿名アクセスを無効にし、Blob のアクセス権限をコンテナーに割り当てます。アカウントの削除やネットワーク設定変更は公開 TLS と Firewall CA の両方に影響します。
- **Log Analytics** は監視用です。初回の公開ルートと参照は、初回 Job に限定した ARM 配備記録で渡します。定期更新は Azure Blob と現行 Policy を照合します。

通常の定期更新は永続状態を使用します。完全撤去では共有 Storage と ACR が削除され、CA Vault は完全削除保護によって保持期間中は同名で再作成できません。撤去後の新規構築は新しい環境名を使います。稼働中に ARM 配備履歴を除去すると、初回引き渡し記録を使う構築の再開に影響します。 [Key Vault の削除保護](https://learn.microsoft.com/en-us/azure/key-vault/general/key-vault-recovery) · [ARM の配備履歴の削除](https://learn.microsoft.com/en-us/azure/azure-resource-manager/templates/deployment-history-deletions)
