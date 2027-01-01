# Azure Language の検出と PII 専用中継のローカル検証

[合成文](../../../tests/fixtures/pii)を使って、[195カテゴリ](../../../docs/reference/gateway/pii-masking-categories.md)の検出結果と、専用中継によるマスキング結果を確認します。

1. 手元の [Runtime.process](../../../apps/pii-relay/pii_relay/runtime.py) が認証済みの合成要求を読み、[mask_payload](../../../apps/pii-relay/pii_relay/masking.py) が検査対象を抽出します。
2. 検証用 APIM の `POST /pii-language-probe/language-current` が専用の Azure Language に合成文を送ります。APIM のマネージド ID を使い、検出結果を手元に返します。
3. 手元の [mask_ranges](../../../apps/pii-relay/pii_relay/pii_language.py) が応答と検出範囲を検査します。専用中継が置換した本文を、検出範囲から求めた期待値と照合します。

検査記録の再利用は行いません。配備先の APIM ポリシー、ACA、Cosmos DB、推論先、WebSocket 接続の受入試験は別途実施します。

## オフラインで検証ツールを確認する

リポジトリのルートから、[専用中継の依存関係](../../../apps/pii-relay/requirements.txt)を導入した仮想環境で実行します。Azure への接続はありません。

```sh
python -B -m unittest tests.clients.test_pii_verification
```

## Azure Language に合成文を送る

この手順は Azure に一時リソースを作成し、課金が発生します。Azure CLI で検証用サブスクリプションを選択し、Bicep と APIM・Azure Language の利用可否、リソース作成とロール割り当ての権限を確認します。例の `tpi` は検証専用の未使用の環境名に置き換えてください。

```sh
python -B scripts/validation/pii_verification.py prepare --environment tpi
python -B scripts/validation/pii_verification.py status --environment tpi
```

`status` で `Succeeded` を確認してから、次を実行します。

```sh
python -B scripts/validation/pii_verification.py test --environment tpi
```

結果は `.local/<environment>/evidence/pii-verification/` に保存します。

- `results.md` は検出状況と処理後の本文、`summary.json` は判定別の集計です。Responses で全カテゴリを確認し、Chat と画像生成のプロンプト、Responses の検査無効時は合成のメール例で確認します。
- `results.json` の `detectorStatus` は期待したタグの検出状況、`policyCheck` は実際の検出範囲とローカルの置換結果の一致を示します。タグが未検出でも、原文が保たれていれば置換の照合は合格になり得ます。カテゴリを明示した追加確認は集計を分けます。
- `probeStatus` は検証用 API の HTTP 状態、`relayErrorStatus` は手元の専用中継が処理を拒否した場合の状態です。検査無効時は Language に接続せず、本文の維持を確認します。

中断した場合は同じ `test` で記録済みの結果から再開できます。検証方法・実行環境の作成時に発行した識別子・API 版・モデル版・検査条件・合成文が一致した場合だけ再開します。以前の方式の記録はそのまま残し、新しい検証には別の環境名を使います。

検証を終えたら、失敗時も含めて一時リソースを回収します。対象の所有タグと構成を確認したうえで専用リソースグループを削除し、`cleanup-result.json` に削除確認と論理削除の照会結果を保存します。

```sh
python -B scripts/validation/pii_verification.py cleanup --environment tpi
```
