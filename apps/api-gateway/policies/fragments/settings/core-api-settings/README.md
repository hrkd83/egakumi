# API設定の準備

`core-api-settings`は、各APIの`<base />`より前で監査情報と制御設定を準備する共通フラグメントです。
共通認証が要求を拒否した場合にも、APIの接続先分類などを監査へ渡せるよう、先に実行します。

呼出元は、API定義から生成したBase64文字列を`gatewayApiSettingsSource`へ保存し、この部品を呼びます。
復元したデータは「API種類」「監査JSON」「制御JSON」の3行です。各JSONは生成時に1行へ整形し、JSON内の改行はエスケープされるため、3行の区切りと混ざりません。配備前に形式を検査します。API固有のデータは各APIに残し、読み込み処理を共有します。
JSON文字列をさらにJSONへ入れる二重のエスケープを避け、配備サイズと実行時のJSON解析を抑えます。
設定のJSON文字列をそのまま渡すことで、日付に見える文字列や数値の表現を共通化のために変換しません。通常HTTPの監査だけは、従来と同じ解析・操作別の選択を行います。

| 変数 | 内容 |
| --- | --- |
| `gatewayApiSettingsSource` | 呼出元APIが用意するBase64形式の設定データ |
| `gatewayApiSettings` | 一度だけBase64を復元した3行の設定データ |
| `gatewayAuditSettings` | 監査用の接続先分類・認証方式・計測対象など |
| `gatewayControlSettings` | APIの操作設定とトークン計数対象 |

通常HTTPの`core-api-operation-constraint`は、ここで準備したJSON文字列`gatewayControlSettings`を読み、`operationConstraints[context.Operation.Id]`から操作の基本設定を取得します。取得した制約は`gatewayOperationConstraint`へ渡します。

[Foundry のモデル能力表](../../../../../foundry/model-capabilities.json) と配備記録は、配備時に公開対象を決めるために使います。制御JSONには掲載候補の一覧、モデル別の出力上限表やその根拠、[Portal の要求設定](../../../../../portal/lib/model-request-options.ts)で管理する出力項目名・画像品質・埋め込み次元を含めません。Realtime セッション作成時に使う `initialOutputTokens` と省略時の `maxOutputTokens`、トークンの利用枠を計数する対象操作は制御JSONに保持します。

操作設定の取得不備を判定するのは、後続の`core-api-operation-constraint`です。操作の設定を取得できない場合は500と`OPERATION_SETTINGS_INVALID`を返します。先行する入力ヘッダー検査の不備とは区別します。

標準の Chat、Responses、画像生成では、`core-api-operation-constraint` は本文を読まずに操作の基本設定を返します。`model` の必須・型の判定は提供元が行います。本文サイズ検査、保存禁止、PII マスキング、監査は各操作の設定に従って引き続き実行します。

[操作設定の部品](../../request/core-api-operation-constraint/README.md) が渡す `maxRequestBytes` を操作単位で適用します。FLUX は操作ごとの固定上流 URI を使用します。監査の `operationId` と申告値の `targetModel` は別々に記録します。

通常HTTPでは、`context.Operation.Id`に対応する専用backendの情報を監査へ反映します。
WebSocket・外部MCP・生成MCPの入口は、API全体の監査設定を使います。
生成MCPの計測役割や元のREST操作ID、WebSocketモデルの更新は従来の処理が担当します。

この部品は本文・キー・トークンを読まず、認証、モデルの許可、入力制約、利用枠を判定しません。
CMの管理・ブラウザー受付など、AIモデル用設定を渡さないAPIへ呼出しを追加しません。

XMLが処理順を示し、同名C#が監査情報の選択式を担当します。
生成時にC#と説明コメントをXMLへ組み込み、Azureには完成したフラグメントを登録します。

`gatewayDecision`では認証方式の設定確認を配備前へ任せ、この箇所の`__AUTHORIZATION_BASE64__`復元・JSON解析を撤去します。APIMの検証済み購読があれば購読情報を、なければ共通認証済みのBearer本人情報を引き継ぎます。方式選択には購読の有無を使い、キー優先と不正キー拒否は先行する共通認証が決定します。後段の`gatewayTargetAllowed`には設定のBase64読取りが残り、続く棚卸で扱います。ソース、Azure資材の読戻し、実接続の受入は対象環境ごとに区別して確認します。

HTTP側の認証結果の組み立ては[core-api-authentication-result](../../authentication/core-api-authentication-result/README.md)が担当します。内部情報の引き渡しに失敗した場合は、呼び出し元が500を返し、監査に記録します。
