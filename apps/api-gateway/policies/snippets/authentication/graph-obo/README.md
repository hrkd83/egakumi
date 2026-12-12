# Microsoft Graph /me の委任認証

`api-publication.bicep`は`graph-profile-v1`のAPIポリシーへ同名XMLとC#を展開します。登録済み`graph_profile_self`のGETは、共通認証・API認可が確定した本人BearerでBrokerの`POST /v1/graph/obo`を呼びます。購読キー経路は現在のCredential Manager本人セッションを確認します。

Brokerの入力は`Gateway.Invoke`を持つ元の委任トークンと、APIMが確定した本人のtenant ID／object IDです。BrokerはGraph OBO専用のユーザー割り当てマネージドIDで`api://AzureADTokenExchange/.default`のトークンを取得し、同じテナントの`egakumi-api`のクライアントアサーションとして提示します。BrokerはGraphの`.default`を要求し、Entraが発行したGraph向けのBearerをAPIMへ渡します。EntraがAPIアプリへの委任同意に基づいてトークンを発行し、Graphが各要求を認可します。`/me`を利用するAPIアプリにはGraph委任`User.Read`を同意します。同じAPIアプリへの追加の委任同意は、そのアプリのGraph向け`.default`の交換にも適用されます。

APIMは元のBearer・接続セッションをGraphへ渡す前に除去します。交換済みトークンをGraphに提示し、`/me`の`id`と認証済みの本人を照合します。アクセストークン・署名済みassertion・claims要求を監査レコードへ含めず、Bearer経路の固定の監査項目`backendAuthentication`に`entraObo`を記録します。交換済みトークンを保存せず、1回の要求で1回交換します。BrokerはMicrosoft Graphへ追加認証を要求できるように、固定のクライアント機能`cp1`を交換時に指定します。

本人BearerでGraphを利用するには、Brokerへの専用マネージドIDの割り当て、対応するEntraアプリのフェデレーション資格情報、Graph委任権限の同意が必要です。購読キー経路はCredential Managerの本人接続を使います。

| HTTP | エラーコード | 呼出し元の扱い |
| --- | --- | --- |
| 401 | `GRAPH_REAUTHENTICATION_REQUIRED` | `WWW-Authenticate`に従い、新たなGateway向けトークンを取得する。構造を確認できたclaimsをbase64で返す。Portalは同一テナントの有効な要求だけでAPI試用の追加認証を開始する |
| 403 | `GRAPH_ACCESS_DENIED` | Graphの権限と本人性の受入条件を確認する |
| 429 | `GRAPH_RATE_LIMITED` | Graphからの`Retry-After`の秒数が示された場合は、その間隔を待つ |
| 503 | `GRAPH_OBO_UNAVAILABLE` | Broker、専用マネージドID、Entraのフェデレーションと交換、Graphの状態を要求IDで確認する |

Azureでの受入では、同一テナントのフェデレーションと管理者同意、Graphの本人一致、実際の条件付きアクセス要求、購読キーのCM経路を確認します。
