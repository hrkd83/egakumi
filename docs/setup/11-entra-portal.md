# 11. egakumi-portalを登録する

前：[10. egakumi-credentialを登録](10-entra-credential.md) · [README](../../README.md#新規クローンから構築する) · 次：[12. egakumi-graphを登録](12-entra-graph.md)

PortalへのサインインとBearerによるAPI試用に使うWebアプリ `egakumi-portal` を登録します。2つのWeb戻り先を設定し、[第06章](06-verify-infra.md#verify-infra)で確認したPortal認証専用のユーザー割り当てマネージドID（UAMI）をフェデレーション資格情報として登録します。

## 構築｜登録に使う値を確認する

| 入力 | 確認元・用途 |
| --- | --- |
| 登録先テナントとサブスクリプション | `.local/<environment>/params.local.json` の `tenantId` と `subscriptionId` |
| Portalの公開HTTPSホスト | 保護paramsの`portal.publicHostName`。以下の2つの戻り先へ同じホストを使う |
| APIアプリのClient ID | [第09章](09-entra-api.md)で設定した `gateway.authentication.entra.audience`。アクセス許可の追加でAPIアプリを特定するために使う |
| Portal認証専用UAMI | [第06章の手順](06-verify-infra.md#verify-infra)で照合した最新の `.local/<environment>/state/latest.json` にある `outputs.portal.authIdentity` |

Azureポータルで対象サブスクリプションのUAMIを開き、テナントと基盤出力の `id`（Resource ID）、`clientId`、`principalId` を照合します。担当が分かれる場合は、確認した入力と結果を同じ環境の保護領域で引き継ぎます。

## Entra｜Portalアプリを登録・設定する

### 1. Webアプリを登録し、2つの戻り先を設定する

Azureポータルで、選択中のディレクトリが保護paramsの `tenantId` が示すテナントであることを確認します。「Microsoft Entra ID」→「アプリの登録」→「新規登録」を開きます。

| 項目 | 設定 |
| --- | --- |
| 名前 | `egakumi-portal` |
| サポートされるアカウント | この組織ディレクトリ内のアカウントのみ（Single tenant） |
| プラットフォーム | Web |
| 登録時に入力するWeb戻り先 | Portalへのサインイン用の `https://<PORTAL_HOST>/api/auth/callback/microsoft` |

1. `<PORTAL_HOST>` には事前に確認した `portal.publicHostName` のホスト名を使います。Microsoftプラットフォームポリシーへの同意が表示されたら、内容を確認し、同意できる場合に「登録」を選びます。

   [![egakumi-portalの単一テナント登録とサインイン用のWeb戻り先](../images/11-entra-portal/01-register-form.png)](../images/11-entra-portal/01-register-form.png)

2. 「概要」でディレクトリ（テナント）ID、アプリケーション（クライアント）ID、オブジェクトIDを `.local/<environment>/` に控えます。テナントを保護paramsの `tenantId` と照合し、Client IDが第09・10章のClient IDと異なることを確認します。作業を再開するときは、控えたClient IDとObject IDで今回の登録を特定します。

   [![Portalアプリの概要でディレクトリ、クライアント、オブジェクトの各IDを確認する位置](../images/11-entra-portal/02-overview.png)](../images/11-entra-portal/02-overview.png)

3. 「認証」（`Authentication (Preview)` と表示される場合があります）→「リダイレクト URI の構成」→「リダイレクト URI の追加」→「Web」で、API試用の接続と再認証の戻り先 `https://<PORTAL_HOST>/api/api-auth/callback` を入力して「構成」を選びます。この戻り先は、試用の接続情報がない既存セッションや、Microsoft Graphからの追加認証にも使います。Webの一覧で、同じ公開HTTPSホストの2件が保存されていることを確認します。

   [![API試用のWeb戻り先を追加する入力欄と構成ボタン](../images/11-entra-portal/03-add-second-web-redirect.png)](../images/11-entra-portal/03-add-second-web-redirect.png)

   [![同じホストのサインイン用とAPI試用用のWeb戻り先を確認する一覧](../images/11-entra-portal/04-web-redirects.png)](../images/11-entra-portal/04-web-redirects.png)

4. 「設定」で「暗黙的な許可およびハイブリッド フロー」のアクセストークン、IDトークン、「パブリック クライアント フローを許可する」をすべて無効にします。 [MicrosoftのリダイレクトURIの追加手順](https://learn.microsoft.com/entra/identity-platform/how-to-add-redirect-uri)

   [![Portalの暗黙的なフローとパブリッククライアントフローが無効な状態](../images/11-entra-portal/05-auth-settings.png)](../images/11-entra-portal/05-auth-settings.png)

### 2. PortalとGatewayのアクセス許可と同意を設定する

| 対象API | 委任アクセス許可 | 用途 |
| --- | --- | --- |
| Microsoft Graph | `openid`、`profile`、`email` | Portalへのサインイン |
| Microsoft Graph | `offline_access` | 試用のアクセストークンを更新できるようにする |
| 第09章の `egakumi-api` | `Gateway.Invoke` | Portalのサインイン時や試用の再認証時に、Gatewayを利用者本人として呼び出す権限を要求する |

1. 「APIのアクセス許可」に既定のMicrosoft Graph `User.Read` が表示されていれば、該当行のメニューから削除します。
2. 「アクセス許可の追加」→「Microsoft Graph」→「委任されたアクセス許可」で、表の4つの許可を選び、「アクセス許可の追加」を実行します。

   [![Portalで使うMicrosoft Graphの委任アクセス許可4件を選択した画面](../images/11-entra-portal/06-graph-delegated-scopes.png)](../images/11-entra-portal/06-graph-delegated-scopes.png)

3. 再度「アクセス許可の追加」を開き、「所属する組織で使用している API」で第09章のAPIアプリを探します。フィルターに `gateway.authentication.entra.audience` のClient IDを入力し、一致する行を選びます。委任アクセス許可で `Gateway.Invoke` を追加します。完全なスコープ名は `api://<API_APP_CLIENT_ID>/Gateway.Invoke` です。

   [![所属する組織のAPI一覧で第09章のAPIをClient IDで絞り込む画面](../images/11-entra-portal/07-select-api-by-client-id.png)](../images/11-entra-portal/07-select-api-by-client-id.png)

   [![APIアプリの委任Gateway.Invokeを選択した画面](../images/11-entra-portal/08-gateway-invoke.png)](../images/11-entra-portal/08-gateway-invoke.png)

4. 一覧に表で指定した委任アクセス許可だけが5件あることを確認します。管理者は「管理者の同意を与えます」を選び、対象アプリと権限を確認して同意します。一覧で5件とも付与済みであることを確認します。

   [![Portalアプリの管理者同意を確定する前の確認画面](../images/11-entra-portal/09-admin-consent-confirm.png)](../images/11-entra-portal/09-admin-consent-confirm.png)

   [![Graphの委任4件とGateway.Invokeの管理者同意が付与済みの一覧](../images/11-entra-portal/10-admin-consent-granted.png)](../images/11-entra-portal/10-admin-consent-granted.png)

5. 利用者割り当てが必須の場合は、受入確認用の利用者を割り当てます。条件付きアクセスを適用している場合は、受入確認用の利用者に適用されるポリシーも確認します。

### 3. フェデレーション資格情報を登録する

1. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で、シナリオに「マネージド ID」を選択します。

   画面はマネージドIDを選ぶ前の入力例です。対象環境では次の手順でPortal認証専用UAMIを選びます。

   [![マネージドIDの選択欄とPortal用の資格情報名を示す未保存の入力例](../images/11-entra-portal/11-uami-federation-form.png)](../images/11-entra-portal/11-uami-federation-form.png)

2. 「マネージド ID を選択」で対象のサブスクリプションを開き、事前に照合したPortal認証専用UAMIを選びます。資格情報名に `portal-auth` など、用途が分かる名前を入力して「追加」を選びます。
3. 保存後に資格情報を開き、発行者が `https://login.microsoftonline.com/<TENANT_ID>/v2.0`、サブジェクトが `authIdentity.principalId`、オーディエンスが `api://AzureADTokenExchange` であることを照合します。`<TENANT_ID>` は保護paramsの `tenantId` です。再開時にこの3項目が一致する資格情報があれば、その設定を使います。 [Microsoftの登録手順](https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)

### 登録結果を確認する

2件のWeb戻り先、フェデレーション資格情報、OIDCと `Gateway.Invoke` の委任アクセス許可、管理者同意を保存後の画面で確認します。認証資格情報はフェデレーションを使い、「クライアント シークレット」と「証明書」の一覧が空であることも確認します。

## 構築｜PortalアプリのClient IDをparamsに追加する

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

保存後にparamsを開き直し、`tenantId` と `portal.authentication.clientId` がPortalアプリの「概要」と一致することを確認します。Entraの設定を確認した結果は `.local/<environment>/evidence/11/` に保存し、第12章へ進みます。

次：[第12章のGraph用アプリ登録](12-entra-graph.md)
