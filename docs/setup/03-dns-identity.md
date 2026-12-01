# 03. Azure DNS用のマネージドIDを準備する

前：[02. 公開DNSの準備](02-public-dns.md) · [README](../../README.md) · 次：[04. 基盤用paramsの設定](04-params.md)

証明書の初回発行と定期更新に使うユーザー割り当てマネージドID（UAMI）を用意します。公開TLS Jobは、設定済みの検証専用ゾーンのリソースIDから対象のTXTレコードのパスを組み立て、このIDでAzure Resource Manager（ARM）を呼び出します。

## 1. 作成先とRBACのスコープを確認する

| 対象 | 確認する内容 |
| --- | --- |
| DNS用UAMI | 基盤の構築・撤去対象RGとは別のRGに保持。Subscription、RG、名前、リージョンを決める |
| DNS用Subscription | Gateway・Portalの公開ゾーンと検証専用ゾーンを保持 |
| 検証専用ゾーン | 第02章で控えた完全なDNSゾーンリソースIDを確認 |
| テナント | DNS用UAMI・DNS用Subscription・証明書用ACA Jobで同じEntraテナントを使う |

DNS担当者は、ロール定義の作成と割り当てに必要な `Microsoft.Authorization/roleDefinitions/write` と `Microsoft.Authorization/roleAssignments/write` を持っていることを確認します。UAMIの作成に必要な権限はID側のRGで用意します。後の基盤構築実行者は、ACA Jobの作成・更新と既存UAMIの割り当てに必要な権限を持つことを確認します。UAMIの割り当てに使える組み込みロールは `Managed Identity Operator` です。

## 2. ユーザー割り当てマネージドIDを作成する

既存IDを使う場合は、**マネージドID**の一覧で対象を開き、Subscription、RG、テナント、用途を照合して次節へ進みます。

1. 新規作成する場合は、[Azure Portal](https://portal.azure.com/)の検索から**マネージドID**を開き、**作成**を選びます。

   ![Azure PortalでマネージドIDを検索する](../images/03-dns-identity/01-search-managed-identities.png)

2. **基本 (Basics)** でIDを置くSubscription、RG、名前、リージョンを指定します。分離スコープは「なし」です。

   ![ユーザー割り当てIDのSubscription・RG・名前・リージョンを設定する](../images/03-dns-identity/02-create-identity-basics.png)

3. **確認と作成**で対象を照合し、**作成**を選びます。

   ![作成前にマネージドIDの設定を照合する](../images/03-dns-identity/03-create-identity-review.png)

4. **デプロイが完了しました**と表示されたら、**リソースに移動**を選び、作成したマネージドIDを開きます。

   ![マネージドIDのデプロイ完了を確認する](../images/03-dns-identity/04-identity-deployment-complete.png)

## 3. 構築とRBACの設定に使うIDを控える

対象のUAMIを開き、**プロパティ**で次の値を控えます。画像は項目の場所を示しています。

![マネージドIDのプロパティでリソースIDとプリンシパルIDを確認する](../images/03-dns-identity/05-identity-properties.png)

| 値 | 用途 |
| --- | --- |
| リソースID | `certificate.azureDnsManagedIdentityResourceId` へ設定。`/subscriptions/` から始まる完全な文字列 |
| オブジェクト（プリンシパル）ID | RBACのロールを割り当てる先。次節の `DNS_UAMI_PRINCIPAL_ID` |

`certificate.azureDnsSubscriptionId` には、[第02章](02-public-dns.md)で確認したDNSゾーンが属するSubscription IDを使います。

## 4. 検証専用ゾーンのTXT操作権限を割り当てる

公開TLS JobはPosh-ACMEの専用TXTアダプターを使います。`certificate.azureDnsValidationZoneResourceId` とGateway・Portalのチャレンジ用CNAME宛先から、検証専用ゾーン内の対象TXTを指定します。DNS用UAMIに付与する権限は下表の3つの操作です。複数環境でDNS用Subscriptionを共有する場合も、各環境のUAMIとその環境の検証専用ゾーンを指定します。 [Azure DNSレコードセットのREST API](https://learn.microsoft.com/en-us/rest/api/dns/record-sets) · [Azure DNSの権限範囲](https://learn.microsoft.com/en-us/azure/dns/dns-protect-zones-recordsets)

| ロール | アクション | 割り当てスコープ |
| --- | --- | --- |
| `ACME TXT Operator` | `Microsoft.Network/dnsZones/TXT/read`、`Microsoft.Network/dnsZones/TXT/write`、`Microsoft.Network/dnsZones/TXT/delete` | 検証専用ゾーンの完全なリソースID |

次はBashとAzure CLIで設定する手順です。共通テナントへサインインしてから、DNS側のSubscription、検証専用ゾーンと公開ゾーンのリソースID、前節のUAMIのプリンシパルIDを保護記録と照合します。公開ゾーンのリソースIDは、そのゾーンの **概要 > JSON ビュー** にある `id` を控えます。

```bash
read -r -p 'DNS subscription ID: ' DNS_SUBSCRIPTION_ID
read -r -p 'Validation DNS zone resource ID: ' DNS_VALIDATION_ZONE_RESOURCE_ID
read -r -p 'Public DNS zone resource ID: ' DNS_PUBLIC_ZONE_RESOURCE_ID
read -r -p 'DNS managed identity principal ID: ' DNS_UAMI_PRINCIPAL_ID
az account set --subscription "$DNS_SUBSCRIPTION_ID"
az account show --query '{subscription:id,tenant:tenantId}' --output table
DNS_SCOPE="/subscriptions/$DNS_SUBSCRIPTION_ID"
DNS_TXT_ROLE="ACME TXT Operator $DNS_SUBSCRIPTION_ID"
az role definition list --name "$DNS_TXT_ROLE" --scope "$DNS_SCOPE" --output json
```

ロール名はDNS用Subscriptionごとに一意にします。一覧で対象のロールを確認し、既存の定義が1件あり、アクションと割り当て可能なスコープが下記と一致すれば再利用します。該当する定義がない場合は作成します。同名の定義が異なる場合は、割り当ての前にDNS担当者と照合します。

```bash
az role definition create --role-definition "$(cat <<JSON
{
  "Name": "$DNS_TXT_ROLE",
  "IsCustom": true,
  "Description": "Manage TXT record sets in the assigned ACME validation zone.",
  "Actions": [
    "Microsoft.Network/dnsZones/TXT/read",
    "Microsoft.Network/dnsZones/TXT/write",
    "Microsoft.Network/dnsZones/TXT/delete"
  ],
  "NotActions": [],
  "AssignableScopes": ["$DNS_SCOPE"]
}
JSON
)"
```

`AssignableScopes` にはロール定義を利用できるDNS用Subscriptionを指定します。実際にUAMIへ権限を付ける範囲は、割り当てコマンドの `--scope` で指定する検証専用ゾーンです。

ロール定義を作成した場合は、先ほどの一覧コマンドで定義を読み戻します。ポータルでは検証専用ゾーンの **アクセス制御 (IAM) > 役割** で `ACME TXT Operator` を検索します。該当行の **ビュー > アクセス許可** を開き、TXTの読み取り、書き込み、削除の3件を確認します。

![カスタムロールのアクセス許可でTXTの読み取り、書き込み、削除を確認する](../images/03-dns-identity/06-acme-txt-operator-permissions.png)

次のコマンドで対象のロール定義IDを取得し、GUIDが1件返ったことを確認します。作成直後に確認できなければ、反映を待って再照会します。続けて、検証専用ゾーンと公開ゾーンでUAMIへの直接割り当てと継承される割り当てを確認します。

```bash
DNS_TXT_ROLE_ID="$(az role definition list --name "$DNS_TXT_ROLE" --scope "$DNS_SCOPE" --query '[].name' --output tsv)"
printf 'TXT operator role ID: %s\n' "$DNS_TXT_ROLE_ID"

az role assignment list --include-inherited \
  --assignee-object-id "$DNS_UAMI_PRINCIPAL_ID" --fill-principal-name false \
  --fill-role-definition-name false \
  --scope "$DNS_VALIDATION_ZONE_RESOURCE_ID" --output json

az role assignment list --include-inherited \
  --assignee-object-id "$DNS_UAMI_PRINCIPAL_ID" --fill-principal-name false \
  --fill-role-definition-name false \
  --scope "$DNS_PUBLIC_ZONE_RESOURCE_ID" --output json
```

検証専用ゾーンで、UAMIのプリンシパルID、ロール定義ID、スコープが一致する割り当てを確認します。公開ゾーンへの割り当てが0件で、検証専用ゾーンに未割り当ての場合は、次のコマンドで割り当てます。

```bash
az role assignment create \
  --assignee-object-id "$DNS_UAMI_PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role "$DNS_TXT_ROLE_ID" --scope "$DNS_VALIDATION_ZONE_RESOURCE_ID"
```

割り当て後に両方の一覧コマンドを再実行します。検証専用ゾーンに対象の割り当てが1件、公開ゾーンには0件であることを確認します。ポータルでは検証専用ゾーンの **アクセス制御 (IAM) > ロールの割り当て** でUAMIを検索し、役割の列に `ACME TXT Operator` で始まるロール名、スコープの列に **このリソース** が表示されることを確認します。

![検証専用ゾーンのIAMでDNS用UAMIへのロール割り当てとスコープを確認する](../images/03-dns-identity/07-validation-zone-role-assignment.png)

既存UAMIで公開ゾーンや他環境のゾーンを読み取り・変更できる割り当てがある場合は、DNS担当者がその割り当てを見直すか、専用UAMIを用意します。定義と割り当ての確認結果は保護記録へ控えます。 [カスタムロールの作成](https://learn.microsoft.com/en-us/cli/azure/role/definition#az-role-definition-create) · [ロールの割り当て](https://learn.microsoft.com/en-us/cli/azure/role/assignment#az-role-assignment-create)

## 5. 基盤構築へ引き継ぐ

[第04章](04-params.md)で、UAMIのリソースIDを `certificate.azureDnsManagedIdentityResourceId` に記入します。第02章で確認したDNS用Subscription ID、検証専用ゾーンのリソースID、CNAMEの宛先2件も同じ環境の保護paramsへ記入します。

構築実行者には、[第05章](05-build-infra.md)でDNS用Subscriptionのゾーン一覧とチャレンジ用CNAMEを読み戻す権限が必要です。初回取得・定期更新では、公開TLS JobがDNS用UAMIで対象TXTを読み取り、必要な検証値を追加し、検証後にその値を回収します。Key VaultにはJob専用の実行IDで接続します。実際のTXT操作と証明書の発行は、[公開TLS Jobの受入試験](../testing/construction-tests.md#公開tls-jobのdns権限)で確認します。

[ユーザー割り当てIDの作成](https://learn.microsoft.com/en-us/entra/identity/managed-identities-azure-resources/manage-user-assigned-managed-identities-azure-portal)
