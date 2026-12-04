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

[第05章の azd up](../../setup/05-build-infra.md) は、既存5種のリソースグループに共通ネットワークと依存リソースを先に用意し、初回 Job がルート鍵と中間 A を発行してから Firewall と Application Gateway を構成します。初回 Job・その署名用アクセス・一時マネージド ID は完了後に回収します。

初回 Job を起動する前に、ワーカー用 NSG とルート・中間 CA 用 Key Vault に診断設定 `core-audit` を作成します。NSG の `NetworkSecurityGroupEvent` と `NetworkSecurityGroupRuleCounter`、両 Key Vault の `AuditEvent` を、この環境の `law-<stem>` だけに送ります。 [第05章の診断設定の確認](../../setup/05-build-infra.md#firewall-ca-の診断設定を確認する)

Firewall CA worker を更新する際は、メンテナーが `main` で **Publish Firewall CA worker** を実行します。成功した実行の Summary に表示される SHA-256 ダイジェストを確認し、GitHub Container Registry から公開イメージを取得できることを確認してから、構築資材のイメージ参照を更新します。 [公開ワークフロー](../../../.github/workflows/firewall-ca-image.yml) · [イメージ参照の定義](../../../scripts/deployment/firewall_ca.py)

| リソースグループ | 配置と名前 |
| --- | --- |
| `rg-<stem>-svc` | `kv-<stem>-rca` と `kv-<stem>-ica`、`cae-<stem>-firewall-ca`、`caj-<stem>-ca-bootstrap`／`-scheduler`／`-issuer`／`-applier`。既存の共通 ACR と証明書用 Storage Account を使い、Blob コンテナー `firewall-ca` と `renew-requests` で状態と依頼を分離する |
| `rg-<stem>-id` | `id-<stem>-firewall-ca`、`id-<stem>-ca-bootstrap`／`-scheduler`／`-issuer`／`-applier`。イメージの取得にはプラットフォームが既存の証明書用プル ID を使う |
| `rg-<stem>-monitor` | 既存の `law-<stem>` に記録し、`ag-<stem>-ops` に通知する |
| `rg-<stem>-nw` | 既存 VNet の `FirewallCaJobSubnet`、`nsg-<stem>-firewall-ca`、`rt-<stem>-firewall-ca`、`nat-<stem>-firewall-ca`、送信用 `pip-<stem>-firewall-ca-egress`。既存の `PrivateEndpointSubnet` に `pe-<stem>-kv-rca` と `pe-<stem>-kv-ica` を追加する |

Job 名が31文字を超える場合は該当名の `-ca` を省きます。専用 ACA 環境のインフラは Azure が管理するリソースグループに作成され、撤去時は ACA 環境と関連付けて確認します。 [Azure が管理するリソース](https://learn.microsoft.com/en-us/azure/container-apps/custom-virtual-networks#managed-resources)

`FirewallCaJobSubnet` は既存 VNet の空き範囲から /27 を選びます。IP 計画で位置を指定する場合は構築時に `network.subnetPrefixes.firewallCa` に入力します。定期更新はその入力ファイルを参照しません。 [Container Apps の専用サブネット](https://learn.microsoft.com/en-us/azure/container-apps/networking)

| 証明書 | Key Vault 上の名前 | Subject | プロファイル |
| --- | --- | --- | --- |
| ルート CA | 署名鍵名 `firewall-inspection-root-ca` | `CN=Firewall Inspection Root CA` | RSA 4096、critical `CA:TRUE, pathLen=2`、critical `KeyCertSign`、自己署名 |
| 中間 CA A | `firewall-inspection-ca-a` | `CN=Firewall Inspection CA A` | RSA 4096、critical `CA:TRUE, pathLen=1`、critical `KeyCertSign`、上のルートで署名 |
| 中間 CA B | `firewall-inspection-ca-b` | `CN=Firewall Inspection CA B` | RSA 4096、critical `CA:TRUE, pathLen=1`、critical `KeyCertSign`、上のルートで署名 |

ルート公開証明書、鍵のバージョン、選択中・発行済みのスロット、切り替えの途中状態は専用のプライベート Blob に保持します。初回の公開証明書と参照は Azure の配備記録にも保持します。コア構築は Firewall Policy に A の名前とバージョン付き Secret URI を設定し、Application Gateway にルート公開証明書を設定します。再配備では既存 Policy の親リソースを書き換えず、CA の切り替え権限を専用 Job に集約します。

## 定期更新

1. 日次のスケジューラー Job が中間 CA の残り有効期間を調べ、90日以下で更新を依頼します。短サイクル検証を行う環境では、設定した更新間隔を過ぎた時点でも更新を依頼します。
2. 署名 Job は実際の Firewall Policy と Azure Blob の稼働中参照を確認します。A が稼働中なら B、B が稼働中なら A で Key Vault 内に新しい鍵と CSR を生成します。署名後に CSR と鍵の組、拡張、ルートへのチェーンを照合し、署名済み証明書を同じ中間 Vault 内で PFX に結合します。
3. 適用 Job は Firewall Policy の論理名とバージョン付き URI をまとめて候補へ切り替えます。プライベートの検査経路で新しく張った HTTPS 接続の証明書チェーンと Application Gateway のバックエンドの正常性を照合します。検証中は旧側の名前・バージョンを保持します。
4. 確認できた候補を Azure Blob の稼働中参照に記録します。検証に失敗したときは、対象設定が処理中に変わっておらず旧版が有効な場合に切り戻し、旧側の実通信を確認します。

A → B の例では `certificateAuthority.name` が `firewall-inspection-ca-b`、`certificateAuthority.keyVaultSecretId` が `https://<INTERMEDIATE_VAULT>.vault.azure.net/secrets/firewall-inspection-ca-b/<Bの新バージョン>` になります。次回は中間 A に新しい鍵とバージョンを発行します。

### dev・stg の短サイクル検証

環境名と標準プロファイルの両方が `dev` の場合は3日、両方が `stg` の場合は7日を、短サイクル切り替えの最短間隔にします。環境の稼働中、日次 Job が継続して判定します。prod は残り90日以下で更新します。

発行時の証明書の有効期間、鍵の仕様、A/B 切り替え時の確認と切り戻しは通常更新の処理を使います。切り戻し後も環境別の間隔を置きます。開始済みの切り替えは、短サイクル設定を外した場合も結果を確認して確定または切り戻します。

隔離試験で1つの証明書名に新旧2バージョンを置くと、Firewall Policy が旧 URI を返していても、実際の TLS で新版が提示されました。別名 A/B を使った切り替えと切り戻しでは、試験中の新規・既存接続で通信断を観測しませんでした。異なる環境・トラフィック条件での切り替えと、無人 Job 全体の動作は実環境で別途確認します。 [Azure Firewall が求める中間 CA の条件](https://learn.microsoft.com/en-us/azure/firewall/premium-certificates#intermediate-ca-certificate-requirements)

## Job と権限

| 実行主体 | 権限 |
| --- | --- |
| 日次スケジューラー | 中間 CA の公開メタデータと状態の読取、専用の依頼 Blob への書込 |
| 署名 Job | ルート鍵1件の読取・署名、中間 Vault の Certificates Get・Create、対象 Firewall Policy の読取、状態 Blob の読取・書込 |
| 適用 Job | 中間 CA の公開メタデータ、対象 Firewall と Application Gateway の読取・バックエンド正常性の確認、対象 Firewall Policy の更新、状態 Blob の読取・書込 |
| Firewall 専用マネージド ID | 専用中間 Vault から PFX を取得するための Secrets Get・List |
| ACA イメージプル専用 ID | 共通 ACR のプル |

ルート鍵は非エクスポートですが、署名 Job の権限を不正利用されると、その鍵で署名される可能性があります。適用 Job の権限を不正利用されると、対象 Policy の CA 以外の設定にも影響が及ぶ可能性があります。Azure RBAC では Firewall Policy の書き込み対象をプロパティ単位に制限できません。Job の起動権限から実行構成を上書きできるため、スケジューラーに他の Job の起動権限は付けません。 [Container Apps Jobs](https://learn.microsoft.com/en-us/azure/container-apps/jobs) · [Firewall Policy の更新 API](https://learn.microsoft.com/en-us/rest/api/firewall/firewall-policies)

CA 用 Job の Azure API、Vault、Blob、ACR への経路は対象 Firewall の検査経路から独立させます。切り替え確認の HTTPS だけ、選択したプライベートバックエンドの固定パスへ対象 Firewall を経由させます。通常更新時の状態と操作は Azure にあり、運用担当者が構築端末の params を受け渡す必要はありません。 [運用時の確認](../../operations/secrets-and-certificates.md#firewallのtls検査用caを監視更新する)

## 共用リソースの境界

- **ACR** は共通の取得専用 ID を ACA のイメージ取得に使います。各ワーカーのコンテナー内にはその ID を公開しません。配備はダイジェスト付きイメージを指定します。インポート中だけ Azure 信頼済みサービス例外を有効にし、完了時と再開時に閉じたことを確認します。例外の有効範囲はレジストリ全体です。 [非公開 ACR へのインポート](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-import-images)
- **Storage** は共有キーと匿名アクセスを無効にし、Blob のアクセス権限をコンテナーに割り当てます。アカウントの削除やネットワーク設定変更は公開 TLS と Firewall CA の両方に影響します。
- **Log Analytics** は監視用です。初回の公開ルートと参照は、初回 Job に限定した ARM 配備記録で渡します。定期更新は Azure Blob と現行 Policy を照合します。

通常の定期更新は永続状態を使用します。完全撤去では共有 Storage と ACR が削除され、CA Vault は完全削除保護によって保持期間中は同名で再作成できません。撤去後の新規構築は新しい環境名を使います。稼働中に ARM 配備履歴を除去すると、初回引き渡し記録を使う構築の再開に影響します。 [Key Vault の削除保護](https://learn.microsoft.com/en-us/azure/key-vault/general/key-vault-recovery) · [ARM の配備履歴の削除](https://learn.microsoft.com/en-us/azure/azure-resource-manager/templates/deployment-history-deletions)
