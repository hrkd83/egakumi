# 03. Azure DNS用のマネージドIDを準備する

前：[02. 公開DNSの準備](02-public-dns.md) · [README](../../README.md) · 次：[04. 基盤用paramsの設定](04-params.md)

証明書の初回発行と定期更新に使うユーザー割り当てマネージドID（UAMI）を用意します。専用ACAの公開TLS Jobは、このIDでDNSゾーンを探索し、[第02章](02-public-dns.md)の検証専用ゾーンでTXTレコードを操作します。

## 1. 作成先とRBACのスコープを確認する

| 対象 | 確認する内容 |
| --- | --- |
| DNS用UAMI | 基盤の構築・撤去対象RGとは別のRGに保持。Subscription、RG、名前、リージョンを決める |
| DNS用Subscription | Gateway・Portalの公開ゾーンと検証専用ゾーンを保持 |
| 検証専用ゾーン | 第02章で控えた完全なDNSゾーンリソースIDを確認 |
| テナント | DNS用UAMI・DNS用Subscription・証明書用ACA Jobで同じEntraテナントを使う |

DNS担当者は、ロール定義の作成と割り当てに必要な `Microsoft.Authorization/roleDefinitions/write` と `Microsoft.Authorization/roleAssignments/write` を持っていることを確認します。UAMIの作成に必要な権限はID側のRGで用意します。後の基盤構築実行者は、ACA Jobの作成・更新と既存UAMIの割り当てに必要な権限を持つことを確認します。UAMIの割り当てに使える組み込みロールは `Managed Identity Operator` です。

## 2. ユーザー割り当てマネージドIDを作成する

1. [Azure Portal](https://portal.azure.com/)の検索から**マネージドID**を開き、**作成**を選びます。既存IDを使う場合はSubscription、RG、用途を照合します。

![Azure PortalでサービスのマネージドIDを検索する](../images/azure-dns-managed-identity/01-search-managed-identities.png)

2. **基本**でIDを置くSubscription、RG、名前、リージョンを指定します。分離スコープは「なし」です。

![ユーザー割り当てIDのSubscription・RG・名前・リージョンを設定する](../images/azure-dns-managed-identity/02-create-identity-basics.png)

3. **確認と作成**で対象を照合し、**作成**を選びます。

![マネージドIDの作成内容を確認する](../images/azure-dns-managed-identity/03-create-identity-review.png)

## 3. 構築とRBACの設定に使うIDを控える

作成したUAMIを開き、**プロパティ**で次の値を控えます。画像は項目の場所を示しています。

![マネージドIDのプロパティでリソースIDを確認する](../images/azure-dns-managed-identity/05-identity-properties.png)

| 値 | 用途 |
| --- | --- |
| リソースID | `certificate.azureDnsManagedIdentityResourceId` へ設定。`/subscriptions/` から始まる完全な文字列 |
| オブジェクト（プリンシパル）ID | RBACのロールを割り当てる先。次節の `DNS_UAMI_PRINCIPAL_ID` |

`certificate.azureDnsSubscriptionId` には、[第02章](02-public-dns.md)で確認したDNSゾーンが属するSubscription IDを使います。

## 4. ゾーン読取と検証TXTを別々のスコープで割り当てる

固定版のPosh-ACME AzureプラグインはSubscriptionのゾーン一覧を取得するため、ゾーンの読取をSubscriptionに割り当てます。レコードを操作する権限は検証専用ゾーンのTXTだけに限定します。 [Posh-ACMEのAzureプラグイン](https://github.com/rmbolger/Posh-ACME/blob/main/Posh-ACME/Plugins/Azure.ps1) · [Azure DNSの権限範囲](https://learn.microsoft.com/en-us/azure/dns/dns-protect-zones-recordsets)

| ロール | アクション | 割り当てスコープ |
| --- | --- | --- |
| ゾーン探索 | `Microsoft.Network/dnsZones/read` | DNS用Subscription |
| 検証TXT操作 | `Microsoft.Network/dnsZones/TXT/read`、`Microsoft.Network/dnsZones/TXT/write`、`Microsoft.Network/dnsZones/TXT/delete` | 検証専用ゾーンのリソースID |

次はBashとAzure CLIで設定する手順です。共通テナントへサインインしてから、入力する値を保護記録と照合します。指定するSubscriptionはDNS側、ゾーンIDは検証専用ゾーン、割り当て先は前節のUAMIのプリンシパルIDです。

```bash
read -r -p 'DNS subscription ID: ' DNS_SUBSCRIPTION_ID
read -r -p 'Validation DNS zone resource ID: ' DNS_VALIDATION_ZONE_RESOURCE_ID
read -r -p 'DNS managed identity principal ID: ' DNS_UAMI_PRINCIPAL_ID
az account set --subscription "$DNS_SUBSCRIPTION_ID"
az account show --query '{subscription:id,tenant:tenantId}' --output table
```

次の例では、ロール名をDNS用Subscriptionごとに一意にします。同じロールが既にある場合は、アクションと割り当て可能なスコープを照合して再利用します。新規作成の場合は、次の順に実行します。

```bash
DNS_SCOPE="/subscriptions/$DNS_SUBSCRIPTION_ID"
DNS_LOOKUP_ROLE="Egakumi DNS Zone Lookup $DNS_SUBSCRIPTION_ID"
DNS_TXT_ROLE="Egakumi ACME TXT Operator $DNS_SUBSCRIPTION_ID"

az role definition create --role-definition "$(cat <<JSON
{
  "Name": "$DNS_LOOKUP_ROLE",
  "IsCustom": true,
  "Description": "Discover public DNS zones for ACME DNS-01 validation.",
  "Actions": ["Microsoft.Network/dnsZones/read"],
  "NotActions": [],
  "AssignableScopes": ["$DNS_SCOPE"]
}
JSON
)"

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

`AssignableScopes` はロール定義を使用できる範囲です。TXT操作の割り当て先は検証専用ゾーンのリソースIDに指定します。

```bash
az role assignment create \
  --assignee-object-id "$DNS_UAMI_PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role "$DNS_LOOKUP_ROLE" --scope "$DNS_SCOPE"

az role assignment create \
  --assignee-object-id "$DNS_UAMI_PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role "$DNS_TXT_ROLE" --scope "$DNS_VALIDATION_ZONE_RESOURCE_ID"
```

DNS用Subscriptionと検証専用ゾーンのIAMで、アクション、割り当てスコープ、プリンシパルIDを確認します。公開ゾーンでもUAMIのアクセスを確認します。公開ゾーンや上位スコープから継承する書き込み権限がある場合は、DNS担当者が既存の割り当てを見直すか、専用UAMIを新規作成してから構築に進みます。証明書の定期更新に両方の割り当てが必要です。 [カスタムロールの作成](https://learn.microsoft.com/en-us/cli/azure/role/definition#az-role-definition-create) · [ロールの割り当て](https://learn.microsoft.com/en-us/cli/azure/role/assignment#az-role-assignment-create)

## 5. 基盤構築へ引き継ぐ

[第04章](04-params.md)で、UAMIのリソースIDを `certificate.azureDnsManagedIdentityResourceId` に記入します。第02章で確認したDNS用Subscription ID、検証専用ゾーンのリソースID、CNAMEの宛先2件も同じ環境の保護paramsへ記入します。

初回取得・定期更新の際、公開TLS JobはDNS用UAMIで検証専用ゾーンに必要なTXTを作成し、該当する検証値を回収します。Key VaultにはJob専用の実行IDで接続します。構築後は[証明書Jobの実行結果と更新](../operations/certificate-jobs.md)を確認します。

[ユーザー割り当てIDの作成](https://learn.microsoft.com/en-us/entra/identity/managed-identities-azure-resources/manage-user-assigned-managed-identities-azure-portal)
