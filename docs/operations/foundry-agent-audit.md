# Foundryエージェントの本文監査とApplication Insightsの認証

標準構築ではFoundryのプロジェクトを作成します。Application Insightsをプロジェクトに接続すると、対象エージェントのサーバー側トレースが自動で有効になるため、接続は以下の保護設定を確認してから行います。モデルのRESTエンドポイントを直接呼ぶAPIの監視には、APIMとFoundryの診断設定を使います。 [Foundryのトレース設定](https://learn.microsoft.com/azure/foundry/observability/how-to/trace-agent-setup) · [監査構成](../reference/audit/audit-log-design.md)

## 接続前に本文の閲覧を制限する

1. 送信先のApplication Insightsと、リンク先のLog Analyticsワークスペースを確認します。共有ワークスペースを使う場合は、`AppGenAIContent` をAnalyticsプラン、保持90日、保護レベル **Protected** とし、Azureで設定値を確認します。本文担当者には通常のログ閲覧権限に加え、必要なスコープと期間に限定して `Privileged Monitoring Data Reader` を付けます。通常の監視者について直接・グループ経由・継承の権限を確認します。Application Insightsのリソースを起点とする照会と、ワークスペースを起点とする照会を確認対象にします。 [保護テーブルの設定](https://learn.microsoft.com/azure/azure-monitor/logs/protected-tables-configure)
2. 初回接続前に保護テーブルを設定できない場合は、本文担当者だけがログを照会できる専用のApplication InsightsとLog Analyticsワークスペースを用意します。専用ワークスペースはワークスペース権限を必須とし、通常監視者が上位スコープ・グループ経由でも本文を読めないことを確認します。閲覧を制限した保存先を用意できるまで、接続を保留します。 [ワークスペースのアクセス制御](https://learn.microsoft.com/azure/azure-monitor/logs/manage-access)
3. Application Insightsがリージョン別の取り込み先を使い、本文が `AppGenAIContent` へ分離される設定を確認します。プレビューの適用が必要な場合は、承認を得てからサブスクリプションの `Microsoft.Insights/protectGenAISensitiveData` を有効化し、ルーティングを無効にするオプトアウトの有無を確認します。SDKやフレームワーク側でも、本文を独自イベントや通常のログに複製する設定を無効にします。 [生成AI本文のルーティングと保護](https://learn.microsoft.com/azure/azure-monitor/app/protect-sensitive-content)
4. 閲覧を制限した送信先を、Foundryの **Connected resources** から **Project managed identity** で接続します。対象Application Insightsのスコープで、プロジェクトIDに `Monitoring Metrics Publisher` を付与します。Hosted agentのコードが独自に送信する場合は、Agent Identityの送信権限と認証設定も確認します。接続文字列はサポートされる構成の送信先情報として扱い、保護領域で管理します。 [FoundryトレースのEntra認証](https://learn.microsoft.com/azure/foundry/observability/how-to/trace-ingestion-entra-authentication)

## 合成データで閲覧と保存を確認する

1. 独立した合成の入力、応答、ツール引数を送ります。本文担当者が `AppGenAIContent` を照会し、`TraceId` と `SpanId` で対象を特定できることを確認します。同じ合成値を、通常監視者がWorkspaceのLogs、Application Insights、Foundryのトレース画面から取得できないことを確認します。保護テーブルへの照会が成功して空結果になる場合は、本文担当者が同じ期間と対象で実データを取得できることと突き合わせます。 [保護テーブルの検証](https://learn.microsoft.com/azure/azure-monitor/logs/protected-tables-configure#verify-your-configuration)
2. 同じ合成値が `AppTraces`、`AppDependencies`、`AppEvents`、使用している他のテーブルやメトリックのディメンションに記録されていないことを確認します。ヘッダーやツール引数に含めた合成の資格情報も検査します。本文が別のテーブルに流れる場合は、ルーティングやSDK設定を修正して合成試験をやり直します。 [生成AI本文の検証](https://learn.microsoft.com/azure/azure-monitor/app/protect-sensitive-content#verify-access)
3. 長期保管を使う場合は、Blob側にも本文専用の閲覧権限を設定します。転送先にワークスペースのアクセス制御は引き継がれないため、通常監視者にアカウントスコープから継承したBlobの読み取りがないことを確認します。標準ワークスペースでは、基盤監査Storageの `am-appgenaicontent` コンテナーを確認し、本番では不変ポリシーが `Locked` で保護された追記が有効であることを確認します。その後、既設のData Exportルールのテーブルを維持したうえで `AppGenAIContent` を追加し、別の合成データが着信することと、通常監視者がBlobから読めないことを確認します。専用ワークスペースを選んだ場合は、そのワークスペースの転送ルールと保護済み保管先で同じ着信・閲覧試験を行います。 [Data Exportの設定](https://learn.microsoft.com/azure/azure-monitor/logs/logs-data-export) · [Blobのアクセススコープ](https://learn.microsoft.com/azure/storage/blobs/assign-azure-role-data-access)

受入結果を保護領域に記録してから、監査対象のトラフィックを開始します。

## Application InsightsをEntra認証の取り込みに切り替える

| 送信元 | 切替前に確認すること |
| --- | --- |
| Foundryのサーバー側トレース | 接続の認証がProject managed identityで、プロジェクトIDに送信先スコープの `Monitoring Metrics Publisher` があること。 |
| Hosted agentの独自計装 | 使う場合は、対応するSDKがAgent Identityで認証し、そのIDに送信先スコープの `Monitoring Metrics Publisher` があること。サーバー側と独自計装の着信を個別に確認します。 |
| 基盤のAzure診断設定、WindowsのAzure Monitor Agent、監査中継 | 診断設定はLog Analytics・監査Storage等、AgentはDCR経由でLog Analytics、監査中継はEvent Hubsへ送信します。これらはApplication Insightsのローカル認証切替の対象外です。 |
| 環境に追加したSDK・製品連携 | 実際の送信先とEntra認証の対応を確認します。ブラウザーのApplication Insights JavaScript SDK、Entra非対応の旧SDK・自動計装はEntra対応のサーバー側計装や認証付き中継への置換を検討します。未対応の連携が必要な間は対象、代替策、再確認条件を記録します。 |

 [Application InsightsのEntra認証と非対応機能](https://learn.microsoft.com/azure/azure-monitor/app/azure-ad-authentication) · [Foundry側の送信ID](https://learn.microsoft.com/azure/foundry/observability/how-to/trace-ingestion-entra-authentication)

1. 対象Application Insightsへの送信元を列挙し、各送信元のEntra構成を確認します。切替前に、Entra認証のみを受け付ける試験用Application Insightsへ各送信元と同等の構成から合成テレメトリーを送り、すべての着信を確認します。必要な送信元で未対応や未確認が残る場合は切替を保留します。
2. 受入後に、対象Application Insightsの **Properties** で **Local Authentication** を無効化します。ARMで `DisableLocalAuth=true` を読み戻し、各送信元の新しい合成テレメトリーが引き続き着信することと、Entra資格情報を持たない合成送信が拒否されることを確認します。 [ローカル認証の無効化](https://learn.microsoft.com/azure/azure-monitor/app/azure-ad-authentication#disable-local-authentication)
3. 切替結果を保護領域へ記録します。正式CLIは再配備前に対象の設定を読み取り、無効化済みの設定を維持します。次回の再配備後も、無効化状態と着信を確認します。
