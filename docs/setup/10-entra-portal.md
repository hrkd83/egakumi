# 10. egakumi-portalを新規登録する

前：[09. egakumi-credentialを登録](09-entra-credential.md) · [README](../../README.md) · 次：[11. egakumi-graphを登録](11-entra-graph.md)

[第05章](05-build-infra.md#5-5-基盤構築の完了を確認する)で作成したPortal認証専用のユーザー割り当てマネージドID（UAMI）を、`egakumi-portal`でフェデレーション資格情報として登録します。Azure基盤とEntraアプリ登録には、保護paramsの`tenantId`が示すテナントを使います。Portalアプリの構成は全プロファイルで共通です。

## Portal専用アプリを作成する

PortalログインとBearerによるAPI試用のために、専用のWebアプリを登録します。同じ依頼でログインとAPI試用の戻り先・権限を登録し、管理者同意を確認します。

### 初期構築で用意するもの

今回の基盤構築の`.local/<environment>/state/latest.json`で`outputs.portal.authIdentity`を確認し、Resource ID、Client ID、Principal IDをAzureポータルのUAMIの値と照合します。フェデレーション資格情報にはUAMIのPrincipal IDを登録し、Portal本体が稼働時にUAMIを選ぶ値にはClient IDを使います。Entra担当に渡す実際のIDは保護された方法で共有します。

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
| API Delegated権限 | API用アプリが公開する`Gateway.Invoke`を、新しいPortal用アプリに追加。完全なscopeは`api://<API_APP_CLIENT_ID>/Gateway.Invoke`。ユーザー本人のアクセストークンでGateway APIを呼ぶための許可。API用アプリの構築・scope公開は[APIアプリの準備](08-entra-api.md)の前提 |
| 管理者同意 | 上記権限を組織の手続きに従って同意 |
| Implicit grant / Public client flows | 無効 |
| 利用者割当・条件付きアクセス | 組織のルールを確認し、割当必須の場合は受入利用者の割当も同じ作業で実施 |

Portalログインで要求する`openid profile email`はOIDCのscopeです。API用OAuthの`offline_access`は更新トークンを要求するscopeです。PortalがGatewayのBearer試用に使うトークンは`Gateway.Invoke`を要求したアクセストークンです。GraphのBearer試用はAPIアプリのOBO用フェデレーション資格情報と委任許可を使います。 [APIアプリのOBO設定](08-entra-api.md#apiのobo用フェデレーション資格情報を登録する)

`/api/api-auth/complete`はPortal内部の完了処理です。戻り先は表の2件を専用Portalアプリへ登録します。公開済みの`Gateway.Invoke`を新しいPortalクライアントへ許可し、管理者同意を付与します。

### Azureポータルで操作する

1. 保護paramsの`tenantId`と同じテナントで、「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開きます。専用PortalアプリをSingle tenantで作成し、WebのPortalログイン戻り先を指定します。
2. 「認証」（`Authentication (Preview)`と表示される場合があります）でWebのRedirect URIを確認し、API用戻り先も同時に追加します。タブに分かれている画面では「リダイレクト URI の構成」からWebを選んで追加し、「設定」でフローを確認します。2件とも実際のPortal公開HTTPSホストを使い、表の固定パスと一致させます。Implicit grantのアクセストークン・IDトークンのチェック、Public client flowsはOFFにします。
3. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」を開き、シナリオに「マネージド ID」を選びます。対象のサブスクリプションとPortal認証専用UAMIを選び、資格情報に用途が分かる名前（例 `portal-auth`）を付けます。 [Microsoftの登録手順](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)
4. 追加後に発行者、Portal認証専用UAMIのPrincipal ID、オーディエンスを表の値と照合します。`<TENANT_ID>`は保護paramsの`tenantId`です。Portal本体は稼働時に専用UAMIで `api://AzureADTokenExchange/.default` のトークンを取得して、Entraへ提示するアプリの資格情報として利用します。
5. 「APIのアクセス許可」→「アクセス許可の追加」でMicrosoft Graphの委任アクセス許可を選び、OIDC用の `openid`、`profile`、`email`、`offline_access` を追加します。Portalで使用しない既定の `User.Read` は削除します。次に「所属する組織で使用しているAPI」で `gateway.authentication.entra.audience` に対応するAPIアプリを選び、委任アクセス許可の `Gateway.Invoke` を追加します。
6. 必要な管理者同意を実施し、許可の種類・対象API・同意状態を確認します。Entra担当が必要とする申請・承認は組織の手続きに従います。
7. 「概要」のDirectory tenant IDとApplication client IDを構築担当へ安全に渡します。Object IDをClient IDの代わりに入力しません。利用者割当必須や条件付きアクセスがある場合は、受入用の利用者も許可されていることを確認します。

同じ作業の最後に、2件のWeb戻り先、フェデレーション資格情報、OIDCの委任アクセス許可、APIの`Gateway.Invoke`、管理者同意を保存後の画面で再確認します。構築担当へはDirectory tenant ID・新PortalのApplication client IDと、この確認が完了した結果を引き継ぎます。Portalログイン・API試用は本体配備後に確認します。

## 登録情報をparamsに追加する

環境別paramsの`portal.authentication.clientId`へPortalアプリのApplication（Client）IDを設定します。実値は`.local/<environment>/params.local.json`だけで管理します。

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

値の例はプレースホルダーです。基盤で使用した同じparamsに専用アプリの登録結果を追加します。Portal専用アプリのClient IDは、UAMI、APIアプリ、CredentialアプリのClient IDと区別します。Graph用アプリとの照合は第11章で行います。

続いて[第11章](11-entra-graph.md)でGraph用アプリを登録します。[第14章](14-deploy-gateway.md)でGatewayを配備してから[第15章](15-deploy-portal.md)でPortal本体を配備し、[第16章](16-verify-deployment.md)でサインイン・Graph・API試用を確認します。 [フェデレーション資格情報の運用](../operations/portal-authentication.md)
