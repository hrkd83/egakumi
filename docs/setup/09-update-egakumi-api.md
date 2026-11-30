# 09. 基盤構築後にegakumi-apiを更新する

前：[08. 共用基盤を構築](08-build-infra.md) · [README](../../README.md) · 次：[10. egakumi-portalを新規登録](10-egakumi-portal.md)

[第02章](02-entra-api.md)で登録した`egakumi-api`に、[第08章](08-build-infra.md#8-5-基盤構築の完了を確認する)で取得したGateway OBO用公開証明書`generated/gateway-obo-public.cer`を登録します。登録先は保護paramsの`entraTenantId`が示す認証テナントです。Entraの登録・同意の権限を持つ担当が公開`.cer`を使い、秘密の署名鍵はKey Vault内で管理します。この設定は全プロファイルで共通です。

## APIのOBO用公開証明書を登録する

1. 認証テナントのアプリ登録で、Application（Client）IDが保護paramsの `gateway.authentication.entra.audience` と一致する `egakumi-api` を開きます。
2. 「証明書とシークレット」→「証明書」で `.local/<environment>/generated/gateway-obo-public.cer` をアップロードします。登録した証明書と有効期限を今回の公開証明書・`state/gateway-obo-certificate.json` と照合します。
3. 「APIのアクセス許可」で、第02章で設定した Microsoft Graph の委任 `User.Read` を確認します。未登録の場合は第02章の手順5を完了してから進みます。 [第02章のGraph委任許可](02-entra-api.md#5-graphの委任許可を設定する)
4. 「状態」で組織の管理者同意を確認します。同意が未付与の場合は、管理者が組織の管理者同意を付与し、状態が更新されたことを確認します。 [Microsoft EntraのOBO](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-on-behalf-of-flow)

通常の初回配備では、Gatewayが同じ環境の保護stateからOBO鍵の版と公開証明書の情報を取得します。

続いて[第10章](10-egakumi-portal.md)で、Portal用の`egakumi-portal`を登録します。
