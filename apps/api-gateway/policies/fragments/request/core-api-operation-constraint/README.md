# 操作設定の取得

[HTTP API テンプレート](../../../api-templates/rest/rest.xml) が共通認証後に呼び出します。
[設定部品](../../settings/core-api-settings/README.md) が用意した `gatewayControlSettings` から、APIM が照合した `context.Operation.Id` に対応する制約を取得します。

- [C# 式](core-api-operation-constraint.cs) は要求本文を読みません。操作の制約を JSON 文字列にして返し、[フラグメント](core-api-operation-constraint.xml) が `gatewayOperationConstraint` に保存します。
- 設定の解析に失敗した場合や、操作の制約がオブジェクトでない場合は空文字を返します。呼出し元が `OPERATION_SETTINGS_INVALID` を監査に記録して 500 を返します。
- 本文のバイト数は [core-model-limits](../core-model-limits/README.md) が操作の `maxRequestBytes` と比較します。
- 固定の転送先は操作直下の `backendUrlTemplate` から配備時に生成します。本文の `model` は書き換えず、[監査部品](../../audit/core-audit-body-model/README.md) が申告された値を取得します。

## 既存の HTTP API からの切替

操作制約を直接返すため、従来の選択結果を返す部品とは出力形式が異なります。APIM の子リソースには同じサービス内のほかの共通部品と揃えて `core-api-operation-constraint` という独立した ID を使用します。[配備定義](../../../../api-publication.bicep) は、この部品を登録してから HTTP API のポリシーを更新します。移行中は既存のリビジョンが参照する部品を保持します。
