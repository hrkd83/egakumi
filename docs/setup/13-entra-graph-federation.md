# 13. egakumi-graphのフェデレーション資格情報を登録する

前：[12. APIMのプロバイダー準備](12-apim-providers.md) · [README](../../README.md#新規クローンから構築する) · 次：[14. Gatewayの配備](14-deploy-gateway.md)

Entra担当が、第12章で受け取った発行者・サブジェクト・オーディエンスを、第11章のGraph用アプリに登録します。

1. 保護記録 `.local/<environment>/state/credential-provider-federation.json` のClient ID、プロバイダー名と、Azureポータルのアプリ登録を照合します。
2. 「証明書とシークレット」→「フェデレーション資格情報」→「資格情報の追加」で「その他の発行者」を選び、APIMが返した3値を登録します。APIMが返したサブジェクトの異なるプロバイダーには、それぞれの資格情報を登録します。同じClient IDに対し同じ3値が複数行にある場合は1件だけ登録します。 [プールと資格情報の上限](../reference/identity/entra-apps.md#プールとフェデレーション資格情報の上限)
3. Entraの4アプリとAPIMの対象プロバイダーを読み取れる担当者が、Azure CLIで保護paramsの `tenantId` と `subscriptionId` に対応するサブスクリプションを選びます。リポジトリのルートで次のコマンドを実行し、4アプリのフェデレーション資格情報を対象のAzure ID・APIMプロバイダーと照合します。クライアントシークレットと署名証明書の登録状況も確認します。

```sh
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE" --verify
```

終了コード `0`、`status: verified`、保護記録の `entraFederationVerified: true` を確認して、Gatewayの構築担当へ引き継ぎます。本人接続と期限後のトークン更新は[Gateway配備後](14-deploy-gateway.md#5-本人接続を試験する)に確認します。

次：[14. Gatewayの配備](14-deploy-gateway.md)
