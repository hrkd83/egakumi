# 12. APIM Credential Managerのプロバイダーを準備する

前：[11. egakumi-graphの登録](11-entra-graph.md) · [README](../../README.md#新規クローンから構築する) · 次：[13. Graph用のフェデレーション資格情報を登録](13-entra-graph-federation.md)

Gatewayの構築担当が、第05章で作成したAPIMに、委任接続の親プロバイダーを用意します。プロバイダー作成に使うClient IDは第11章で登録したGraph用アプリのものです。構築担当は作成結果をEntra担当へ引き継ぎます。

1. Azure CLIで配備対象のサブスクリプションと共通の `tenantId` を選びます。対象APIMのプロバイダーを作成でき、対応するEntraアプリ登録を読み取れるアカウントを使用します。
2. リポジトリのルートで、4アプリのClient IDを記入済みの保護paramsと、第05章の基盤の配備記録を使います。最初のコマンドで計画とプロバイダー数を確認し、続いて `--execute` でプロバイダーを準備します。

```sh
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE"
python3 -B scripts/deployment/prepare_gateway_federation.py --config "$DEPLOY_PARAMS_FILE" --execute
```

プロバイダーにはAPIバージョン `2025-09-01-preview` を使います。`--execute` はGraph用アプリの設定を読み取り、APIMで不足しているプロバイダーを作成してから、全対象の発行者・サブジェクト・オーディエンスを読み戻します。 [APIMのフェデレーション仕様](https://learn.microsoft.com/en-us/azure/api-management/credentials-configure-common-providers#microsoft-entra-provider)

終了コード `0` と `status: providers-ready` を確認します。同じ環境の `.local/<environment>/state/credential-provider-federation.json` の発行者・サブジェクト・オーディエンスを、プロバイダー名・Client IDと一緒にEntra担当へ保護された方法で引き継ぎます。

次：[13. Graph用のフェデレーション資格情報を登録](13-entra-graph-federation.md)
