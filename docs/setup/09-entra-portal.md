# 09. egakumi-portalを新規登録する

前：[08. egakumi-credentialを登録](08-entra-credential.md) · [README](../../README.md) · 次：[10. egakumi-graphを登録](10-entra-graph.md)

[第05章](05-build-infra.md#5-5-基盤構築の完了を確認する)で作成したPortal認証専用のユーザー割り当てマネージドID（UAMI）を、`egakumi-portal`でフェデレーション資格情報として登録します。Azure基盤とEntraアプリ登録には、保護paramsの`tenantId`が示すテナントを使います。Portalアプリの構成は全プロファイルで共通です。

## Portal専用アプリを作成する

PortalログインとBearerによるAPI試用のために、専用のWebアプリを登録します。同じ依頼でログインとAPI試用の戻り先・権限を登録し、管理者同意を確認します。

### この章で使う基盤構築の結果

今回の基盤構築の`.local/<environment>/state/latest.json`で`outputs.portal.authIdentity`を確認し、Resource ID、Client ID、Principal IDをAzureポータルのUAMIの値と照合します。フェデレーション資格情報にはUAMIのPrincipal IDを登録します。Entra担当に渡す実際のIDは保護された方法で共有します。

### 一度の登録依頼に含める設定

以下のドメインとIDは独立した例示・プレースホルダーです。実際の値は対象環境の保護入力・保護stateから担当者間で確認します。

登録作業前に、構築担当が次の入力を確認します。PortalアプリのClient IDは新規作成後に決まります。

| 入力 | 確認元・用途 |
| --- | --- |
| テナント | 保護paramsの`tenantId`。AzureのUAMIとPortal・APIのアプリ登録に使うテナント |
| Portalの公開HTTPSホスト | 保護paramsの`portal.publicHostName`。以下の2つの戻り先へ同じホストを使う |
| APIアプリのClient ID | 保護paramsの`gateway.authentication.entra.audience`。アクセス許可の追加で既存APIアプリを選ぶために使う |
| Portal認証専用UAMI | 今回の基盤構築の保護state。Resource ID、Client ID、Principal IDを照合する |

| 項目 | 設定 |
| --- | --- |
| 登録先テナント | 保護paramsの`tenantId` |
| アプリ | 専用Portalアプリ。名前は組織の命名規則で決める |
| サポートされるアカウント | この組織ディレクトリ内のアカウントのみ（Single tenant） |
| プラットフォーム | Web |
| PortalログインのRedirect URI | `https://portal.example.com/api/auth/callback/microsoft` |
| API用Redirect URI | `https://portal.example.com/api/api-auth/callback`。API試用の追加認証からPortalへ戻る固定経路 |
| フェデレーション資格情報 | Portal認証専用UAMI。発行者 `https://login.microsoftonline.com/<TENANT_ID>/v2.0`、サブジェクトはUAMIのPrincipal ID、オーディエンス `api://AzureADTokenExchange` |
| GraphのOIDC Delegated権限 | `openid`、`profile`、`email`、`offline_access`。ID tokenとAPI用更新トークン要求に対応する同意を同じ作業で確認 |
| API Delegated権限 | API用アプリが公開する`Gateway.Invoke`を、新しいPortal用アプリに追加。完全なscopeは`api://<API_APP_CLIENT_ID>/Gateway.Invoke`。ユーザー本人のアクセストークンでGateway APIを呼ぶための許可。API用アプリの構築・scope公開は[APIアプリの準備](07-entra-api.md)の前提 |
| 管理者同意 | 上記権限を組織の手続きに従って同意 |
| Implicit grant / Public client flows | 無効 |
| 利用者割当・条件付きアクセス | 組織のルールを確認し、割当必須の場合は受入利用者の割当も同じ作業で実施 |

`openid`、`profile`、`email`はPortalのサインイン用、`offline_access`は更新トークン取得用、`Gateway.Invoke`はAPI試用用の許可です。

### Azureポータルで操作する

1. 保護paramsの`tenantId`と同じテナントで、「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開きます。専用PortalアプリをSingle tenantで作成し、WebのPortalログイン戻り先を指定します。
2. 「認証」（`Authentication (Preview)`と表示される場合があります）でWebのRedirect URIを確認し、API用戻り先も同時に追加します。タブに分かれている画面では「リダイレクト URI の構成」からWebを選んで追加し、「設定」でフローを確認します。2件とも実際のPortal公開HTTPSホストを使い、表の固定パスと一致させます。Implicit grantのアクセストークン・IDトークンのチェック、Public client flowsはOFFにします。
3. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」を開き、シナリオに「マネージド ID」を選びます。対象のサブスクリプションとPortal認証専用UAMIを選び、資格情報に用途が分かる名前（例 `portal-auth`）を付けます。 [Microsoftの登録手順](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)
4. 追加後に発行者、Portal認証専用UAMIのPrincipal ID、オーディエンスを表の値と照合します。`<TENANT_ID>`は保護paramsの`tenantId`です。
5. 「APIのアクセス許可」→「アクセス許可の追加」でMicrosoft Graphの委任アクセス許可を選び、OIDC用の `openid`、`profile`、`email`、`offline_access` を追加します。Portalで使用しない既定の `User.Read` は削除します。次に「所属する組織で使用しているAPI」で `gateway.authentication.entra.audience` に対応するAPIアプリを選び、委任アクセス許可の `Gateway.Invoke` を追加します。
6. 必要な管理者同意を実施し、許可の種類・対象API・同意状態を確認します。Entra担当が必要とする申請・承認は組織の手続きに従います。
7. 「概要」のDirectory tenant IDとApplication client IDを構築担当へ安全に渡します。Object IDをClient IDの代わりに入力しません。利用者割当必須や条件付きアクセスがある場合は、受入用の利用者も許可されていることを確認します。

同じ作業の最後に、2件のWeb戻り先、フェデレーション資格情報、OIDCの委任アクセス許可、APIの`Gateway.Invoke`、管理者同意を保存後の画面で再確認します。構築担当へはDirectory tenant ID・新PortalのApplication client IDと、この確認が完了した結果を引き継ぎます。

## 登録情報をparamsに追加する

同じ環境の`.local/<environment>/params.local.json`を開きます。`portal.publicHostName`の設定済みの値を維持し、`portal`の中に`authentication.clientId`を追加します。PortalアプリのApplication（Client）IDを設定します。

```json
{
  "portal": {
    "publicHostName": "portal.example.com",
    "authentication": {
      "clientId": "<PORTAL_ENTRA_CLIENT_ID>"
    }
  }
}
```

保存後にparamsを開き直し、追加したClient IDをPortalアプリの「概要」と照合します。登録内容と同意を確認した結果を同じ環境の保護証跡に保存します。

次：[第10章のGraph用アプリ登録](10-entra-graph.md)
