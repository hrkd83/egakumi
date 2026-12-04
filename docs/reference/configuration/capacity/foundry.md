# Foundryの容量

[3環境の初期配備値](../environment-capacity.md)

初期配備の候補28件は、サービス別 config の `modelDeployments` で配備名・モデル名・形式・配備先を管理する。`prod`・`stg`・`dev` は、対象サブスクリプションと `foundryLocation` の `AIServices`／`S0` カタログを照会する。新規配備では、一般提供（GA）版のある SKU を `DataZoneStandard`、`GlobalStandard`、`Standard` の順で選ぶ。その SKU 内で最新の GA 版を選び、Azure が許可する最小の正の容量で配備する。処理場所の範囲は選ばれた配備種別に従う。 [Foundryのサービス別config](../../../../infra/config/capacity/foundry.json) · [Microsoftの配備種別](https://learn.microsoft.com/azure/ai-foundry/foundry-models/concepts/deployment-types)

新規配備の対象は、カタログで `GenerallyAvailable` と確認でき、モデルの推論・SKU の提供が終了していない版。選んだ SKU に該当する版が1つならその版を採用し、複数なら日付形式は日付順、整数形式は数値順で選ぶ。複数の版を比較できない場合は、候補を記録して構築を止める。 [Foundryのライフサイクル](https://learn.microsoft.com/azure/foundry/openai/concepts/model-retirements#programmatic-methods-to-check-model-lifecycle-and-deprecation) · [Azureのモデル一覧](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/models/list#accountmodel)

カタログを最後まで取得し、対象のモデルが一覧にないか、対象 SKU で使える GA 版がないと確認できた場合は、その候補だけをスキップする。カタログを取得できない場合、必要な情報が欠けている場合、選んだ版・SKU の最小容量やクォータ・配備可能量を確保できない場合は、構築を止める。手動配備を含む既存配備と新規配備をアカウントごとに数え、32件の上限と照合する。同じ利用枠の消費量はアカウントをまたいで合算する。 [容量の事前確認](../../../operations/deployment.md#容量の事前確認) · [Foundryの配備数上限](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/quotas-limits#resource-limits-per-azure-subscription-per-region) · [Azureのモデル配備可能容量](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/model-capacities/list)

構築後は、モデルを使う環境に割り当てられたクォータと必要な処理量を見て、Microsoft Foundryポータルで配備ごとの容量を設定する。この運用上の割当でGatewayの上流を検証する。 [配備容量の変更手順](../../../operations/foundry.md#容量だけを変更する)

基盤を再実行すると、正常な既存配備の版・SKU・容量を Azure から読み戻して維持する。配備時に具体的な版と `NoAutoUpgrade` を指定する。Gateway と Portal は基盤で確認した配備記録からモデルを参照する。表の件数は初期候補数で、実際の配備件数は提供状況によって決まる。 [Foundryのモデル版管理](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/model-versions)

| 用途 | 論理キー | Azureリソース名 | 初期候補とAPI |
| --- | --- | --- | --- |
| 言語 | `foundryLanguage` | `aif-<stem>-language` | 12件。Chat Completions、Responses、組み込みのテキストPII。Claude Messagesは手動追加 |
| 音声 | `foundryAudio` | `aif-<stem>-audio` | 5件。Live、Realtime、文字起こし。SpeechとVoice LiveのサービスAPIも接続 |
| クリエイティブ | `foundryCreative` | `aif-<stem>-creative` | 5件。GPT Image・FLUXによる画像の生成・編集 |
| 検索・判定 | `foundryWorkflow` | `aif-<stem>-workflow` | 6件。Embedding 3件、Rerank 2件、Decision 1件 |
| 文書解析 | `documentIntelligence` | `di-<stem>` | モデル配備0件。専用のDocument Intelligence（`FormRecognizer` `S0`）で事前構築済みのOCR・レイアウト解析を提供 |

`<stem>` は `<環境名>-<製品名>`。Document Intelligence には Azure の推奨略称 `di` を付ける。各 Foundry アカウントには `proj-<stem>-<用途>` を作り、新しい Foundry ポータルでは対応するプロジェクトから開く。Private Endpointは `pe-<stem>-foundry-<用途>` とし、用途には `language`、`audio`、`creative`、`workflow`、`document` が入る。各NICはPrivate Endpoint名に `-nic` を付ける。 [Azure の推奨略称](https://learn.microsoft.com/azure/cloud-adoption-framework/ready/azure-best-practices/resource-abbreviations) · [Foundryとプロジェクトの配置](../../../operations/foundry.md#foundryとプロジェクトの配置)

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
