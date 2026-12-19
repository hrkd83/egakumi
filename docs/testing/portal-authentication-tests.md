# Portal認証とGateway OBOの構築・受入試験

[APIのフェデレーション資格情報](../setup/06-entra-api.md)、[Portalアプリの登録](../setup/08-entra-portal.md)、[Portal個別配備](../setup/13-deploy-portal.md)の受入に使います。

## ローカルで確認する契約

`npm --prefix apps/portal test` で、外部接続を模擬したPortalの認可コード交換・更新、認証エラー、ログインの `tid` と `oid`、API試用のセッションを確認します。Brokerでは専用UAMIのクライアントIDとトークン交換用スコープを使うこと、ユーザーの認証・権限の判定と失敗時の扱いを確認します。Gatewayに届く利用者トークンとアプリのclient assertionを区別し、どちらも例外やログへ出力しないことを確認します。ローカルSQLの契約は [SQL統合試験](portal-local-auth.md#sql統合試験だけを実行する) を参照してください。

購読キーの接続テストでは、Portal への要求がタイムアウトする場合と、Portal が Gateway からタイムアウト応答を受け取る場合を合成応答で試します。どちらも画面には HTTP 504 と応答元が表示され、購読キーの有効性は未確認と案内されることを確認します。

Graph と Responses では、Gateway が HTTP 401・429・503 を返したときも確認します。合成応答の本文を二つのストリームに分け、片方を未読のままにしても、Portal が本文の破棄完了を待たずに判定結果と Gateway の HTTP ステータスを返すことが合格条件です。

## 実環境の構築試験

| 順序 | 操作・観測 | 合格条件 |
| --- | --- | --- |
| 1 | Portalの `authentication` を省略して `azd up` | 基盤とPortalの初期Container App、用途別の2つのUAMIが作成される |
| 2 | 保護stateとUAMIの照合 | `outputs.portal.authIdentity` と `outputs.gatewayFoundation.graphOboIdentity` のResource ID、Client ID、Principal IDがそれぞれ現物と一致し、共通テナントに属する |
| 3 | 同じ基盤の構築を再実行 | 用途別のUAMIが再利用される。Portal本体の配備後は初期サンプルへ戻らない |
| 4 | 手動Entra登録 | 用途別アプリのフェデレーション資格情報の発行者、Principal ID、オーディエンスが現物と一致する。Portalの固定callback、委任アクセス許可、管理者同意を確認できる |
| 5 | Gateway、Portalの順に個別配備 | Gateway成功後にPortalのイメージ・DB初期化・権限を準備する。各Container AppのUAMI割当とPortal本体の公開ヘルスを確認できる |

## 認証・切替・復旧試験

| 対象 | 合格条件 |
| --- | --- |
| ログイン | 専用UAMIから交換用トークンを取得し、共通テナントで認可コードを交換できる。公開HTTPSのcallback、Secure Cookie、認証済み `tid`・`oid` を確認する |
| 初回サインインとAPI試用 | API試用が有効な環境で、新しいPortalセッションの初回サインインからそのまま「試す」を実行できる。同意済みの `Gateway.Invoke` が本人のセッションに結び付き、認可コード交換とトークン更新で同じPortal用の資格情報が使われる |
| API試用の接続と再認証 | 試用の接続情報がない既存セッションと、条件付きアクセスが追加認証を要求する場合は、案内に従い同じMicrosoftアカウントで接続できる。別アカウントや期限切れの取引での接続は拒否し、サインアウトで試用資格情報を利用できなくなる |
| Graph OBO | Gateway OBO専用UAMIを使って本人の `/me` が得られる。別人、期限切れ、誤ったテナントやscopeのトークンは拒否される |
| 手入力の購読キー | Portal にサインインし、Responses と Microsoft Graph それぞれで接続結果を確認する。キー送信時に入力欄が空になり、無効キーを Gateway が拒否した場合は拒否を表示する。サインアウト後の接続テストは拒否する |
| 購読キーでの Graph 本人接続 | 有効なキーで `409 ConnectionRequired` を受け、案内から別タブを開いて Portal と同じアカウントで Microsoft 認証を完了する。元タブで完了を確認し、同じ本人の `/me` の HTTP 200 と成功表示を確認する。別人・期限切れ・消費済みの取引で再実行できず、画面にキー・照会秘密・接続セッション・プロフィール本文が出ないことを確認する |
| フェデレーション不一致 | 試験環境でマネージドIDやフェデレーション資格情報が不一致の場合に交換が拒否される。失敗を記録し、認証データやアクセストークンはログに出力されない |
| IDの切替・復旧 | 対象アプリとUAMIの組を照合して切り替えた後に、ログイン、API試用、Graph OBOを再確認する。切り戻す場合は、以前のUAMIと対応するフェデレーション資格情報が有効な間に行う |

実施した内容と証跡は、同じ環境の `.local/<environment>/evidence/` に保護保存します。ローカル試験の成功と、Azureでのフェデレーション・実接続の成功を別々に記録します。
