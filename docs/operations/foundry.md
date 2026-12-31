# Foundryモデルの容量・版・配備を変更する

[共通確認](common.md) · [モデル設定](../reference/configuration/config-options.md)

`prod`・`stg`・`dev` の初回配備、候補追加、既存配備の増枠は Foundry 専用の入口で計画・反映する。Azure から読み戻した配備名・版・SKU・容量は環境の `state/foundry-deployment.json` で確認する。容量や版を一配備ずつ変更する場合は以下の手順を使う。 [Foundryモデルの個別配備](../tips/foundry-model-deployment.md) · [初期容量とクォータ](../reference/configuration/capacity/foundry.md)

## Foundryとプロジェクトの配置

`<stem>` は `<環境名>-<製品名>`。新規基盤は、モデル用 Foundry を4つ、Document Intelligence 専用リソースを1つ作る。図のモデル数は配備候補の件数を示す。

```text
rg-<stem>-svc
├─ aif-<stem>-language                    Foundryアカウント
│  ├─ proj-<stem>-language                Foundryプロジェクト
│  │  └─ appi-<プロジェクトの識別子>       Application Insights 接続
│  ├─ モデル候補 17件                     Chat Completions・Responses
│  └─ Azure Language                     テキストPII検出・マスキング
├─ aif-<stem>-audio                       Foundryアカウント
│  ├─ proj-<stem>-audio                   Foundryプロジェクト
│  ├─ モデル候補 5件                      Live・Realtime・文字起こし
│  └─ Azure Speech                       Speech REST・Voice Live
├─ aif-<stem>-creative                    Foundryアカウント
│  ├─ proj-<stem>-creative                Foundryプロジェクト
│  └─ モデル候補 7件                      画像の生成・編集
├─ aif-<stem>-workflow                    Foundryアカウント
│  ├─ proj-<stem>-workflow                Foundryプロジェクト
│  └─ モデル候補 9件                      Embedding・Rerank・Decision
└─ di-<stem>                              Document Intelligence専用（FormRecognizer S0）
   └─ 事前構築済みモデル                 OCR・レイアウト解析
```

4つの Foundry アカウントに用途別のプロジェクトを1件ずつ作る。新しい Foundry ポータルでは、画面左上のプロジェクト一覧から対象の用途を選ぶ。プロジェクトの表示名は `services.projectDisplayName` に用途を添え、説明には `services.projectDescription` を使う。エンドポイントは `https://<FOUNDRY_RESOURCE>.services.ai.azure.com/api/projects/proj-<stem>-<用途>`。名前・ID・エンドポイントは `state/latest.json` の `outputs.foundryProjects` で確認する。 [Foundry ポータルの構成](https://learn.microsoft.com/azure/foundry/how-to/navigate-from-classic) · [プロジェクトのBicep定義](../../infra/modules/services/services.bicep)

モデル配備は親の Foundry アカウントに属する。プロジェクトの機能をポータルから操作する場合は、利用者に対象プロジェクトの権限を付与し、プライベート接続からアクセスする。language プロジェクトのマネージド ID には、親 Foundry の利用権限と Application Insights へのテレメトリ送信権限を付与する。Hosted Agents や業務用の接続は、用途が決まった段階で追加する。 [Foundry の構成](https://learn.microsoft.com/azure/foundry/concepts/architecture) · [プライベート接続](https://learn.microsoft.com/azure/architecture/ai-ml/architecture/baseline-microsoft-foundry-chat#ingress-to-foundry)

APIMは標準API定義のID・公開パスと `<API ID>-backend` というバックエンドIDを使う。Foundry向けAPIは `foundry` 項目の値 `foundryLanguage`、`foundryAudio`、`foundryCreative`、`foundryWorkflow` で接続先を選ぶ。テキストPIIはlanguageのCognitive Servicesエンドポイントを使い、APIMのマネージドIDにはlanguageのリソーススコープで `Cognitive Services Language Reader` を付与する。Claude Messagesの手動公開はlanguageのMessagesエンドポイントを使う。文書解析は基盤出力の `documentIntelligence` を使い、解析開始と結果取得を同じ専用リソースへ送る。 [Claudeの手動公開](claude-messages.md) · [モデル配備とAPIの対応](../reference/configuration/capacity/foundry.md) · [文書解析の契約](../reference/gateway/document-analysis.md)

APIMと管理VMから5つのリソースへの通信は、Private Endpointを経由する。5つのPrivate EndpointのIPをNSGの共通HTTPS規則の宛先に使う。documentのPrivate EndpointにはCognitive ServicesのPrivate DNSゾーンを関連付ける。Azure Firewallの外向き許可規則は外部サービス宛てを扱い、Application GatewayのWAFポリシーは公開パスに適用する。 [NSG定義](../../infra/modules/network/network-bindings.bicep) · [Firewallの外部宛先生成](../../scripts/deployment/helpers/firewall_destinations.py) · [WAFの用途別構成](../testing/waf-compatibility.md#用途別のポリシー構成)

## コンテンツフィルターを確認する

新規配備ではFoundryの標準設定を出発点とする。初期配備は個別のフィルターポリシーを指定せず、既存配備の増枠では容量だけを変更する。配備成功の記録だけでは、適用中のポリシーや遮断動作は確認できない。

1. 公開するモデルごとに、Foundryポータルで対象のアカウント、配備名、版、関連付けられたコンテンツフィルターを照合する。既存のカスタム設定は保持する。
2. 対応する入力・出力の種類、カテゴリ別のしきい値と遮断・注釈の別を確認する。Prompt Shieldsの対応と有効化は別に確認する。標準設定で必要な保護を満たせない場合は、対象操作ごとに追加の対策を決める。
3. 隔離した検証環境で承認済みの合成入力を使い、通常応答と必要な遮断・注釈を確認する。WAF・APIM・モデルのどこで拒否されたかを区別し、結果は環境別の保護領域に残す。

Azure OpenAIの標準コンテンツフィルターは、埋め込みとWhisperなどの音声モデルには適用されない。Speech、Decision、Rerank、他社モデル、画像の対応範囲はサービス・モデル別に確認する。HTTPの保護、API認可、ツールの実行権限は引き続き各層で制御する。 [Microsoftのコンテンツフィルター仕様](https://learn.microsoft.com/en-us/azure/ai-foundry/openai/concepts/content-filter) · [WAFの検査範囲](../testing/waf-compatibility.md#受付容量と検査範囲)

## 構築済み環境でリージョンを変える

同じ Foundry アカウントへのモデルの追加・更新は個別配備で行う。Azure の `Microsoft.CognitiveServices/accounts` はアカウントのリージョン移動に対応していない。基盤の再構築時は、既存アカウントのリージョンが新しい `foundryLocations` と異なると反映前に停止する。 [Azure のリージョン移動の対応表](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/move-support-resources#microsoftcognitiveservices)

配置先を変更すると、その用途の診断設定は新しいリージョンの専用監査Storageを使う。変更前に保管先と保持条件を確認し、過去の記録は従来の保管先で保全する。再配備後はアカウントとプロジェクトの診断設定を読み戻し、新しい保管先への着信を確認する。 [監査ログの設計](../reference/audit/audit-log-design.md)

別リージョンに切り替える場合は、移行先のアカウントと必要なプロジェクトを用意し、移行先でモデルの版・SKU・容量を照合して配備する。Private Endpoint・DNS・マネージド ID の権限、監査の送信先、Gateway と Portal の参照先を移行計画に含める。language を移す場合は Credential Broker のテキスト PII 検査も新しい接続先で確認する。新しい接続先へ切り替えた後も、受入とロールバックの確認が済むまで既存アカウントを保持する。同じ環境内で別名のアカウントに切り替える操作は別途移行手順を要する。 [Private Endpoint のリージョン条件](https://learn.microsoft.com/en-us/azure/private-link/private-endpoint-overview#private-endpoint-properties) · [Gateway配備](../setup/15-deploy-gateway.md) · [受入確認](../setup/17-verify-deployment.md)

## 容量だけを変更する

1. `modelDeployments[].foundry` で配備先を特定し、Azure Portal で対象アカウントのサブスクリプションとリソースグループを照合する。Microsoft Foundry ポータルでは、対応する `proj-<stem>-<用途>` を選ぶ。 [Microsoft Foundryポータル](https://ai.azure.com/)
2. **Manage** → **Quota** を開く。対象モデル・版・SKUに適用される割当単位、残り枠と **Scope** を確認する。トークン単位のモデルは TPM、リクエスト単位のモデルは RPM など、表示される単位で扱う。共有枠の場合は、他の配備や環境の利用分も含めて変更値を決める。現在値と変更値は環境別の保護記録に控える。 [クォータの共有範囲](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/quotas-limits#check-quota-management-scope)
3. 対象の詳細を開き、**Affiliated deployments using shared quota** で変更する配備名を照合する。**Actions** の鉛筆アイコンから容量を入力して保存する。モデル・SKUごとに、画面が示す単位と許容範囲に従う。 [Microsoftの割当変更手順](https://learn.microsoft.com/en-us/azure/foundry/how-to/quota#view-and-request-quotas-in-foundry-portal)
4. クォータ画面を更新し、配備の割当が指定した値になったことを確認する。Azure OpenAIの割当変更は反映に最大15分かかることがある。公開済みのAPIは同じ配備名で小さい合成要求を送り、応答を確認する。設定値、API疎通、負荷試験の結果は別々に記録する。 [反映時間とレート制限](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota#view-and-request-quotas-in-foundry-portal)

容量を手動で下げる場合は、次回の Foundry 個別配備の増枠計画に含まれ得ることを確認する。配備を維持したまま容量だけを変更した場合は、Azure の読み戻しと業務動作を確認する。

## 版変更・新規配備を明示する

共通手順に従い、環境のparams、基盤記録、対象Foundryと配備名を照合する。現在のモデル・版・SKU・容量と変更内容を保護記録に控える。
[モデル保守スクリプト](../../scripts/operations/model.py)は対象を一配備ずつ照合する。既定で計画を作成し、同じ引数に `--execute` を付けて反映する。

| 作業 | 対象と入力 | CLIの指定 |
| --- | --- | --- |
| 既存モデルの版変更 | 同じモデル名・形式・SKU で提供される GA 版を指定。運用中の容量と更新方針を保持 | `--intent update --model-version '<MODEL_VERSION>' --allow-version-change` |
| 異なるモデルを追加 | Foundry の候補に正式モデル名と配備先・形式を追加。標準の配備名は正式モデル名を使い、Microsoft 形式には予約語を避けるための別名を指定できる | [Foundryモデルの個別配備](../tips/foundry-model-deployment.md#計画と配備)で計画を確認してから反映 |

版変更・作成は一対象への PUT で行う。`create` は既存名の上書きを拒否する。標準候補で別 SKU の既存配備を置き換える場合は、次の手順を使う。
非既定のdynamic throttling等、版PUTで安全な保持を表現できない設定がある場合は停止する。
版変更の計画では、稼働中の SKU と容量が引き継がれることを確認する。標準プロファイルで追加した候補や以前スキップした候補は、Foundry の個別配備で提供状況を判定する。公開対象から見送られた既存配備は、同じモデルと `GlobalStandard` の GA 版を明示して版を変更し、個別配備を再実行して公開対象を更新する。単独の `--intent create` は検証済みの配備記録にある版・SKU が構築先で引き続き GA と確認できる場合に使う。単独作成の容量には、Azure が返す対象 SKU の最小値を使う。

計画・要求受付・読戻し結果は、環境別 `state/operations/` に保護保存する。期限内の `Succeeded` と設定一致を確認する。同じ配備へのポータル操作とスクリプトの反映は時間を分ける。標準プロファイルで版を変更した場合は、Foundry の個別配備の計画で新しい版が採用されることを確認する。計画の対象と増枠の予定を確認してから反映し、検証済みの `state/foundry-deployment.json` を更新する。

## モデル変更後に反映する範囲

| 変更 | 実行する工程 |
| --- | --- |
| 既存配備の容量変更 | Foundry で反映・読戻しを行い、同じ配備名で代表 API の応答を確認する |
| 同じ配備名・配備先での互換性のある版変更 | Foundry の版と配備記録を更新し、公開中の API 契約と Portal の試用が引き続き成立することを確認する |
| 公開済みの Chat・Responses に対応するモデルを同じ接続先に追加 | Foundry の配備を確認し、対象操作の `model` に配備名を指定して応答を確かめる。 [呼び出し手順](apim.md#chatとresponsesでfoundryの配備を使う) |
| Responses の掲載候補を更新 | [一覧を同期](#responsesの一覧を同期する)し、Portal と Codex の表示を確認する |
| その他の Portal の掲載・試用だけを更新 | 操作ごとの候補と Foundry の配備記録を照合し、第16章の Portal 個別配備で表示を更新する |
| 公開する操作の追加・終了、入力制約や固定転送先の変更 | 第15章の Gateway 個別配備で API の公開設定に反映する。Portal の掲載・試用が変わる場合は、第16章の Portal 個別配備も続けて行う |

公開設定を変更する場合、現行の Gateway 個別配備コマンドは Broker・SQL の工程と API 公開をまとめて実行する。配備対象の選び方と Portal を更新する入口は運用手順を参照する。 [Gateway配備](../setup/15-deploy-gateway.md#4-gatewayを配備する) · [Portal配備](../setup/16-deploy-portal.md) · [構築後の更新](deployment.md#同じ環境を更新する)

操作ごとの候補を更新するときは、追加したいモデルの API と操作に対応する欄を確認する。 [操作ごとのモデル候補](../reference/gateway/api-definitions.md#操作ごとのモデル候補)

| 確認するもの | 正本・確認先 |
| --- | --- |
| 公開する操作、操作ごとの制約、接続先 | `apps/api-gateway/apis/` の対象 API |
| Chat・Realtime WebSocket の対応モデルと出力上限 | [モデル能力表](../../apps/foundry/model-capabilities.json) の `entries` |
| OpenAI 画像・FLUX・文字起こし・埋め込み・Rerank・Decision の掲載候補 | 同じ能力表の `operationModels[API名][操作名]` |
| Responses と Codex のモデル選択欄 | [言語用 Foundry の実配備](../reference/gateway/foundry-model-catalog.md#responsesの候補を同期する) と [選択欄の確認](apim.md#codexの掲載モデルを確認する) |
| Portal のテキスト出力項目名、画像の `quality`、埋め込み次元 | [モデルごとの要求設定](../../apps/portal/lib/model-request-options.ts) |
| Portal の表示・ガイド・試用 | 検証済みの配備と API 定義・モデル能力表から生成した[カタログ](../../apps/portal/lib/model-catalog.ts) |

新しい API 方式や表示実装が必要なモデルは、その改修を検証してから公開する。

## Responsesの一覧を同期する

初回は対応する Gateway と Portal のイメージを配備する。一括配備では同じ実配備一覧を両アプリに渡す。手動でモデルを追加・更新・廃止した後や片方だけを配備した後は、[同期コマンド](../../scripts/operations/sync_responses_catalog.py)を使う。APIM の公開操作と Enterprise の `model_catalog_url` はそのまま利用する。

```sh
python3 -I -B scripts/operations/sync_responses_catalog.py --config "$DEPLOY_PARAMS_FILE"
python3 -I -B scripts/operations/sync_responses_catalog.py --config "$DEPLOY_PARAMS_FILE" --execute
```

1. 先に Azure の読取りだけで、対象件数と差分のあるアプリを確認する。言語用 Foundry の配備、APIM のバックエンド、両方の Container Apps の読取り権限が必要になる。計画と反映の記録は選択環境の `state/operations/` に保存する。
2. 反映時は Container Apps の更新権限で、差分のあるアプリのカタログ設定だけを変更する。Broker、Portal の順に、差分のないアプリも含めて稼働中のリビジョンを照合する。途中で停止した場合は両方の起動状態と保護記録を確認し、再度計画して残る差分を反映する。
3. Portal の Responses 候補と Codex の一覧を配備名で照合する。Portal では `model-router` が先頭になる。Codex では基底モデル名が `model-router` の配備を除き、[掲載条件](../../apps/credential-broker/README.md#配備と公式カタログの照合)を満たす候補に絞る。GPT は基底モデルの世代が新しい順、同一世代では Astra、Sol、Terra、Luna の順に並ぶ。同順位は配備名順とし、世代を判別できないモデルは末尾に掲載する。Codex で既定モデルを指定しない場合や Portal の購読接続テストでは、それぞれの一覧の先頭が使われる。

全ページを読み取れないときは更新を中止する。意図した候補ゼロ件の場合だけ、同期コマンドに `--allow-empty` を付ける。初期構築などで空の一覧を配る場合は Gateway、Portal または一括配備のコマンドに `--allow-empty-responses` を付ける。

## 既存の標準候補をGlobalStandardへ置き換える

Foundry の計画で同名の別 SKU 配備が検出された場合は、対象と現行 SKU を Microsoft Foundry で照合する。既存の `DataZoneStandard` または `Standard` 配備を `GlobalStandard` に移す場合は、稼働先を確認してから明示的に置き換える。

1. 対象の Foundry アカウント、配備名、モデル名・形式・版・SKU、容量、版更新方針を保護記録に保存する。対象リージョンの `GlobalStandard` で現在提供されている GA 版、最小容量、対象 SKU の空きクォータと配備可能量を確認する。 [モデル版と容量の選定](../reference/configuration/capacity/foundry.md)
2. APIM の公開操作と接続先、Portal のカタログ、対象配備を呼ぶアプリやエージェントを確認する。Chat／Responsesで配備名を直接指定する利用先も確認する。参照を調整できる利用先は確認済みの代替配備へ切り替え、同じ名前を使い続ける利用先には削除から再作成までの停止時間を見込む。旧配備を削除する前に対象と影響範囲を確認する。
3. Microsoft Foundry で対象モデルの旧配備を削除し、配備一覧から消えたことを確認する。**Manage** → **Quota** で旧 SKU の使用量に削除が反映されるまで待つ。新しい SKU の空き枠を確認し、[Foundryモデルの個別配備](../tips/foundry-model-deployment.md#計画と配備)で同じ Foundry アカウント・配備名・モデル名・形式に対する新規配備を計画する。他の対象を含む計画全体を確認してから反映する。
4. Azure で新しい配備が `Succeeded` となり、SKU・版・容量が一致することを確認する。更新済みの `state/foundry-deployment.json` を使って Gateway と Portal を順に反映し、代表 API 呼び出しで公開・試用を確認する。

## 失敗・再開・元への復旧

応答不明・未完了・利用枠不足では変更値を反映済みと記録しない。変更要求は自動再送しない。
同じ配備IDと操作履歴を読み、進行中なら完了を待つ。要求が成功している場合は実物と正本を
照合し、再作成しない。`create`を重ねて既存資源へ上書きする復旧は使わない。

容量を戻す場合は、ポータルで対象配備の割当を記録した旧値に設定する。
旧版へ戻す場合は、記録した版が現在の SKU で引き続き GA として提供されていること、利用枠と API の互換性を確認する。`--intent update --model-version '<記録した版>' --allow-version-change` で計画を確認してから反映する。
成功状態・旧値・代表要求まで確認し、戻せない場合は現在値と残件を記録する。

## モデル配備を終了する

1. 対象の配備を利用する Gateway の公開操作、Codex の配布データ、Portal の掲載と試用、直接接続するアプリ・エージェントを確認し、代替先や終了時期を決める。
2. 標準候補を終了する場合は、`apps/foundry/models.json` と、参照しているモデル能力表・API 定義から対象を外す。Foundry の個別配備で検証済み一覧を更新し、Gateway の計画を確認する。この段階では対象の配備は Azure に残り、配備数とクォータ使用量に含まれる。
3. 最後の候補を外すと API や操作が今回の計画から外れる場合は、APIM の API・操作・リビジョンと参照先を照合する。Gateway の通常配備で `state/gateway-api-changes.json` の `delete` に管理対象の旧経路が含まれることを確認し、反映後にも操作一覧と有効なポリシーを読み戻す。共有先や所有範囲を確認できず停止した場合は、依存関係を確認してから再試行する。 [APIMの公開設定](apim.md)
4. Gateway の設定と Portal の掲載を順に反映する。Bearer と購読キーの両経路および直接利用先を確認し、旧モデルへの参照が解消してから、Microsoft Foundry ポータルで対象配備を手動で削除する。配備一覧と利用枠への反映を確認する。環境全体を終了する場合は[環境の撤去](teardown.md)に従う。

[Microsoftのモデル配備API](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/deployments/create-or-update?view=rest-microsoftfoundry-accountmanagement-2025-06-01)
と[容量更新API](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/deployments/update?view=rest-microsoftfoundry-accountmanagement-2025-06-01)も参照する。
