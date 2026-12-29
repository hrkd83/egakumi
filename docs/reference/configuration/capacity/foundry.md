# Foundryの容量

[3環境の初期配備値](../environment-capacity.md)

初期配備の候補38件は、`apps/foundry/models.json` の `common.services.modelDeployments` で配備名・モデル名・形式・配備先を管理する。Foundry の個別配備は `prod`・`stg`・`dev` 共通で、モデルが属するアカウントのリージョンを `foundryLocations` から解決し、そのリージョンの `AIServices`／`S0` カタログを照会する。標準の新規配備には `GlobalStandard` の最新 GA 版と `NoAutoUpgrade` を使う。処理場所の範囲は Global Standard の仕様に従う。 [Foundryのモデル設定](../../../../apps/foundry/models.json) · [Microsoftの配備種別](https://learn.microsoft.com/azure/ai-foundry/foundry-models/concepts/deployment-types)

新規配備の対象は、カタログで `GenerallyAvailable` と確認でき、モデルの推論・`GlobalStandard` の提供が終了していない版。対象の版が1つならその版を採用し、複数なら日付形式は日付順、整数形式は数値順で選ぶ。採用できる版を確認できない新規候補は理由を記録して見送る。 [Foundryのライフサイクル](https://learn.microsoft.com/azure/foundry/openai/concepts/model-retirements#programmatic-methods-to-check-model-lifecycle-and-deprecation) · [Azureのモデル一覧](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/models/list#accountmodel)

取得したカタログで新規モデルの有効な GA 版が見つからない場合、クォータと配備可能量から最小容量を確認できない場合、アカウントの配備数が上限の32件に達した場合は、該当する新規候補をスキップし、確認できた候補の処理を続ける。アカウントごとの配備数とクォータ使用量には、手動配備と標準候補から外して Azure に残っている配備も含める。Foundry アカウントの所有や既存配備の識別情報を照合できない場合は、個別配備を止める。 [Foundryモデルの配備計画](../../../tips/foundry-model-deployment.md#計画と配備) · [Foundryの配備数上限](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/quotas-limits#resource-limits-per-azure-subscription-per-region)

容量の配分では、Azure が報告するクォータ残量と対象モデル・版・SKU の配備可能量の両方を使う。アカウント間で共有する利用枠は合算し、新規候補に配備名順で最小容量を割り当てる。残りは配備名順に利用可能な上限まで配分する。TPM や RPM など、各 SKU が使う割当単位に従う。反映中に残量が減った場合は、当初の計画を上限として容量を引き下げる。 [Azureのモデル配備可能容量](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/model-capacities/list) · [配備容量の変更手順](../../../operations/foundry.md#容量だけを変更する)

Foundry の個別配備では、正常な同名の `GlobalStandard` 配備を照合し、増枠の根拠を確認できた既存配備は残量の範囲で増枠する。追加容量を確認できないときや、既存の廃止予定版で安全に増枠できないときは稼働中の版・容量を維持する。同じアカウントに別 SKU の同名配備がある場合は、利用先を確認して明示的に置き換える。 [既存配備の手動置換](../../../operations/foundry.md#既存の標準候補をglobalstandardへ置き換える) · [Foundryのモデル版管理](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/model-versions)

個別配備の結果を `state/foundry-deployment.json` に保存し、配備結果の検証やオフライン計画に使う。Gateway と Portal の通常の反映時には Azure 上の配備を照合する。表の件数は初期候補数で、実際の配備件数は提供状況によって決まる。

| 用途 | 論理キー | Azureリソース名 | 初期候補とAPI |
| --- | --- | --- | --- |
| 言語 | `foundryLanguage` | `aif-<stem>-language` | 17件。Chat Completions、Responses、組み込みのテキストPII。Claude Messagesは手動追加 |
| 音声 | `foundryAudio` | `aif-<stem>-audio` | 5件。Live、Realtime、文字起こし。SpeechとVoice LiveのサービスAPIも接続 |
| クリエイティブ | `foundryCreative` | `aif-<stem>-creative` | 7件。GPT Image・FLUXで画像を生成し、対応モデルは編集にも使う |
| 検索・判定 | `foundryWorkflow` | `aif-<stem>-workflow` | 9件。Embedding 4件、Rerank 4件、Decision 1件 |
| 文書解析 | `documentIntelligence` | `di-<stem>` | `documentIntelligenceLocation` に専用のDocument Intelligence（`FormRecognizer` `S0`）を置き、事前構築済みのOCR・レイアウト解析を提供 |

`<stem>` は `<環境名>-<製品名>`。Document Intelligence には Azure の推奨略称 `di` を付ける。各 Foundry アカウントには `proj-<stem>-<用途>` を作り、新しい Foundry ポータルでは対応するプロジェクトから開く。Private Endpointは `pep-<stem>-foundry-<用途>` とし、用途には `language`、`audio`、`creative`、`workflow`、`document` が入る。付随するNICには `nic-<stem>-foundry-<用途>` を明示する。接続先のIPアドレスは、各Private Endpointが返すすべてのNICのリソースIDを使って取得する。 [Azure の推奨略称](https://learn.microsoft.com/azure/cloud-adoption-framework/ready/azure-best-practices/resource-abbreviations) · [Foundryとプロジェクトの配置](../../../operations/foundry.md#foundryとプロジェクトの配置)

APIMのバックエンド接続枠は実際の接続先ホストごとに計測する。同じホストのパス、プロジェクト、配備名を変えても接続枠は共有される。各FoundryのPrivate EndpointにはOpenAI・Cognitive Services・Foundry ServicesのPrivate DNSゾーンを関連付ける。documentのPrivate EndpointにはCognitive ServicesのPrivate DNSゾーンを関連付ける。 [FoundryのFQDNとPrivate Endpoint](https://learn.microsoft.com/en-us/azure/foundry/how-to/upgrade-azure-openai#private-network-configuration) · [Private EndpointのDNSゾーン](https://learn.microsoft.com/en-us/azure/private-link/private-endpoint-dns)

| 設定する場所 | 設定する内容 |
| --- | --- |
| Foundryのモデル配備 | 用途別のFoundryにモデル・バージョン・配備名・配備種別を設定する。Standardはモデル別のTPM・RPMを確認し、ClaudeはRPM・非キャッシュ入力TPM・出力TPMを確認する。対象モデルがProvisioned対応で処理枠の予約が必要なら、ピークRPM、入出力トークン、キャッシュ率でPTUを算定し、該当配備に割り当てる。 |
| APIMのBackendsとAPIポリシー | Foundry向けはAPI定義の`foundry`に従い、文書解析は`documentIntelligence`の専用ホストへ送る。Claude Messagesを公開するときはlanguageのMessages用ホストを手動登録する。TLS検証、バックエンド認証、Private DNSへの解決を確認する。 |

PTUは対応するProvisioned配備の容量単位である。Claudeは提供形態と配備種別を確認し、対応するクォータを確保する。 [Claudeの手動公開手順](../../../../apps/api-gateway/policies/portal-examples/claude-messages.md) · [PTUの算定](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/provisioned-throughput-sizing) · [Claudeの配備種別](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/claude-models-hosting-comparison)

通常・ストレス試験で最も多い接続先が上限の75%以内（12ユニットで18,432本以内）に収まるか、モデルクォータと応答の基準も含めて検証する。別の公式ホストを使う場合は、認証と状態の互換性、APIMでの接続数を実測する。会話や音声セッションを継続するAPIは関連操作が同じ接続先へ届くことを確認し、配信途中の切断を記録する。 [Azure OpenAI v1のエンドポイント](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle)

通常ピークはモデル合計24,000 RPM。仮の8,000入力／1,000出力トークンで、入力1億9,200万 TPM、出力2,400万 TPM相当。ストレス時はその2倍となる。本番公開前に、モデル別の利用比率、RPM・TPMまたはPTU、配備可能容量、キャッシュ適用時の消費を確定する。現在はモデルごとにリージョン別とサブスクリプション共通の割当があるため、自動の容量事前検査は選択リージョンのusageとモデルの配備可否を確認する。利用枠が複数リージョンや環境で共有される場合、FoundryポータルのScopeと既存配備を確認し、環境を合計して残枠に収まるか照合する。ClaudeのGlobal Standardは同一サブスクリプション内で同一モデル・版の枠を共有する。`prod` の利用枠は `stg`・`dev` の試験で消費しないよう、サブスクリプションの分離または環境ごとの割当を確認する。Gatewayの最大負荷は合成バックエンドで検証し、実モデルは割当、応答、429を別途確認する。 [Foundryの割当範囲](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/quotas-limits#check-quota-management-scope) · [Claudeのクォータ](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/claude-models-quotas-limits)

## モデル・上流API別の計測

| サービス | 容量を測る単位と受入 |
| --- | --- |
| Foundryモデル全般 | テキスト・埋め込み・画像・リランク・意思決定を、モデル、版、配備SKU、TPM/RPM、画像等の固有単位で集計する。音声やリアルタイムモデルは接続時間・開始数も計測する。 [Foundryのモデル分類](../../gateway/foundry-model-catalog.md) · [モデルのクォータ](https://learn.microsoft.com/en-us/azure/foundry/openai/quotas-limits) |
| Speech・リアルタイム音声 | Foundryの有料枠を使う。Speech S0の参考値はリアルタイムSTT 100同時、TTS 30要求/秒。現行の短音声RESTは対象APIの条件で測る。Voice Liveも新規接続/分・トークン/分・セッション時間を別に確かめる。WebRTCではAPIMを通る制御用WebSocketと上流へ直接届くメディア通信を分けて計測する。 [Speechのクォータ](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/speech-services-quotas-and-limits) · [短音声のREST API](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/rest-speech-to-text-short) |
| Document Intelligence | 専用のS0リソースからRead／Layoutを利用する。既定値は解析開始15件/秒、結果取得50件/秒。文書ページ数と結果ポーリングによる増幅を含め、必要なら枠を申請する。 [Document Intelligenceのクォータ](https://learn.microsoft.com/en-us/azure/ai-services/document-intelligence/service-limits) |
| Language PII | 機能別の秒・分のレート、同時に送る文書数、文書文字数を照合する。対象がマルチサービス枠の場合はその行を使う。 [Languageの制限](https://learn.microsoft.com/en-us/azure/ai-services/language-service/concepts/data-limits) |
