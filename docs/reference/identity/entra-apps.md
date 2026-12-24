# Entraアプリと認可

共用基盤の構築後、同じ `tenantId` のEntraテナントに4つのシングルテナントアプリを登録します。 [テナントの設定](../../setup/04-params.md#azureとentraのテナント指定)

| アプリ | 使う場所 | Entraの設定と配備入力 |
| --- | --- | --- |
| `egakumi-api` | Gatewayへの委任アクセスと、Graphに対するOn-Behalf-Of（OBO） | `api://<API_APP_CLIENT_ID>/Gateway.Invoke` を公開します。アクセストークンをv2にし、Graphの委任 `User.Read` を設定します。Client IDは `gateway.authentication.entra.audience` に指定し、基盤のGateway OBO専用マネージドIDのフェデレーション資格情報を登録します。 |
| `egakumi-graph` | APIM Credential ManagerのGraph用OAuthプロバイダー | Graphの委任 `User.Read` とAPIMのWeb戻り先を設定します。`credentialProviders.graphDelegated.clientId` にこのアプリのClient IDを指定し、APIMが返したフェデレーション資格情報を登録します。 |
| `egakumi-credential` | Credential Brokerがブラウザーで利用者本人を確認する | `/auth/connections/browser/identity-callback`をWeb戻り先に設定し、`openid profile`の同意と本人確認専用マネージドIDのフェデレーション資格情報を登録します。`gateway.authentication.credentialLogin.identity.clientId` にClient IDを指定します。 |
| `egakumi-portal` | Portalへのログインと、画面からのBearer API試用 | Web戻り先は `/api/auth/callback/microsoft` と `/api/api-auth/callback` です。OIDCと `Gateway.Invoke` の委任許可を設定し、基盤のPortal認証専用マネージドIDのフェデレーション資格情報を登録します。 `portal.authentication.clientId` にPortalアプリのClient IDを指定します。 |

設定は[第09章のAPI](../../setup/09-entra-api.md)、[第10章のCredential](../../setup/10-entra-credential.md)、[第11章のPortal](../../setup/11-entra-portal.md)、[第12章のGraph用アプリ](../../setup/12-entra-graph.md)に従います。

## Gatewayの利用者認可

利用アプリは、認証テナントから `api://<API_APP_CLIENT_ID>/Gateway.Invoke` を要求します。APIMはv2トークンの署名、issuer、テナント、期限、`aud`、委任scopeを検証します。トークンの `aud` にはスコープURIに含まれるClient IDのGUIDが入ります。Portalへのサインイン用IDトークンと、Gateway向けアクセストークンは別です。ユーザー単位の上限は共通configの `gateway.authentication.entra.userLimits` を参照します。 [Gatewayの認証契約](gateway-authentication.md)

| 呼び出し | GatewayからGraphへの接続 |
| --- | --- |
| `Gateway.Invoke` 付きBearerで `GET /tools/graph/v1/me` | OBOで本人のGraphトークンを取得します。APIアプリの委任 `User.Read` が必要です。 |
| APIM購読キーで同じAPIを呼ぶ | Credential Managerで本人のGraph接続を選びます。本人接続セッションが必要です。 |

Portalは前者を含むBearer試用を提供します。購読キーの例外発行と管理は基盤管理者がAPIMで行います。 [Credential Managerの本人接続](credential-manager-login.md)

## 構築と受入

1. 公開DNS・DNS用ID・paramsを準備し、`azd up` でAPIM、DB、OBO・Credential・Portal認証の専用マネージドIDを作成します。 [基盤の構築](../../setup/05-build-infra.md)
2. [基盤構築の結果](../../setup/06-verify-infra.md)、[第07章のDNS検証](../../setup/07-notification-dns.md)、[第08章の通知準備](../../setup/08-notification-delivery.md#notification-standby)を確認したら、Entra担当がAPI・Credential・Portal・Graphを順に登録します。 [SQLの基盤準備](../../setup/05-build-infra.md#sqlの基盤を準備する) · [Graph用アプリの登録](../../setup/12-entra-graph.md)
3. 構築担当がGraph用アプリのClient IDでAPIMプロバイダーを準備します。Entra担当が`egakumi-graph`へ資格情報を登録し、APIMとEntraアプリを読み取れる担当が4アプリのフェデレーションを照合します。 [APIMのプロバイダー準備](../../setup/12-entra-graph.md#12-3-構築担当がapimプロバイダーを準備する) · [Graph用の資格情報登録](../../setup/12-entra-graph.md#12-4-entra担当がフェデレーション資格情報を登録する) · [設定の照合](../../setup/12-entra-graph.md#12-5-照合担当がentraとapimの設定を確認する)
4. Foundryモデルを個別配備し、配備記録を確認してからGateway、Portalの順に配備します。GatewayではBrokerと本人接続、APIとポリシーを確認します。 [Foundryモデルの個別配備](../../setup/14-deploy-foundry.md) · [Gatewayの配備](../../setup/15-deploy-gateway.md#4-gatewayを配備する) · [Portalの配備](../../setup/16-deploy-portal.md)
5. PortalへのログインとAPI試用、Graph OBO、購読キーとCredential Manager本人接続を確認します。テナント・audience・委任scopeが正しくないトークンや、他の本人接続セッションを拒否することも確認します。 [配備後の受入](../../setup/17-verify-deployment.md) · [実経路試験](../../testing/integration-tests.md)

CodexをOAuthクライアントとして使う場合は、共用基盤の配備後に利用者側でアプリを別途登録します。 [CodexのGateway OAuth手順](../../tips/codex-gateway-oauth.md)

## プールとフェデレーション資格情報の上限

この資材ではAPIM Credential Managerの物理プロバイダー1個を1プールとして使います。APIMがプロバイダーごとに返す発行者・サブジェクト・オーディエンスを読み戻し、同じアプリでサブジェクトの異なるプールには資格情報を各1件登録します。標準のGraph 12プールが異なるサブジェクトを返す場合、Graph用アプリに12件を登録し、8件の余裕があります。構築CLIは1つのClient IDに対応する物理プロバイダーの総数を20個までに制限します。 [Entraの上限](https://learn.microsoft.com/en-us/graph/api/resources/federatedidentitycredentials-overview?view=graph-rest-1.0) · [APIMの上限](https://learn.microsoft.com/en-us/azure/api-management/credentials-overview#limits)

| 単位 | 上限・標準値 |
| --- | --- |
| Entraアプリ1件 | フェデレーション資格情報20件。委任スコープとプール内の利用者接続はこの枠を使わない |
| APIMインスタンス1台 | Credential Managerプロバイダー1,000個 |
| Credential Managerプロバイダー1個 | 利用者接続10,000件。資材の標準値は1プールあたり8,000件 |

## Work IQへの拡張

委任スコープの追加はフェデレーション資格情報を消費しません。Work IQに接続するには、組織での有効化、必要な委任権限への管理者同意、Work IQ向けの委任トークンが必要です。Graph用プロバイダーはGraphをリソースに指定しているため、Work IQには別のトークン取得経路を用意します。 [Work IQの認証](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/api-overview#authentication-and-security) · [Work IQの委任権限](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/permissions)

- **Bearer経路**は、APIアプリのフェデレーションを使い、OBOでWork IQ向けのトークンを取得する案です。
- **購読キー経路**でCMを使う場合は、`egakumi-workiq` をWork IQ専用のEntraアプリとし、Work IQのリソースを指定するプロバイダーを使う設計です。Graphは `egakumi-graph` とGraph用プロバイダーを使います。CMはプロバイダーごとに対象リソースを一つ指定します。 [APIMのEntraプロバイダー仕様](https://learn.microsoft.com/en-us/azure/api-management/credentials-configure-common-providers#microsoft-entra-provider)

GraphとWork IQでそれぞれ12プールを持ち、APIMが各プールに異なるサブジェクトを返す場合、各Entraアプリに12件ずつ登録します。20件の枠は各アプリに適用されます。Work IQ側は今後の設計です。CM用資材のリソースURIはHTTPSに限定されており、Work IQのApplication ID URIは `api://workiq.svc.cloud.microsoft` です。CMのEntraプロバイダーが使うOAuth v1エンドポイントで認可・更新まで動くかを確認してから実装します。 [Work IQのApplication ID URI](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/permissions#application-id-uri)
