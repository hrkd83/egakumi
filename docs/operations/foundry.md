# Foundryモデルの容量・版・配備を変更する

[共通確認](common.md) · [モデル設定](../reference/configuration/config-options.md)

`prod`・`stg`・`dev` の初回構築では、提供されている候補を選定した SKU の最小容量で配備する。実際の配備名・版・SKU は環境の `state/latest.json` の `foundryModels` で確認する。構築後は、承認されたクォータと用途を確認し、Microsoft Foundry の画面で配備ごとに容量を調整する。 [初期容量とクォータ](../reference/configuration/capacity/foundry.md)

## Foundryとプロジェクトの配置

`<stem>` は `<環境名>-<製品名>`。新規基盤は、モデル用 Foundry を4つ、Document Intelligence 専用リソースを1つ作る。図のモデル数は配備候補の件数を示す。

```text
rg-<stem>-svc
├─ aif-<stem>-language                    Foundryアカウント
│  ├─ proj-<stem>-language                Foundryプロジェクト
│  │  └─ appi-<プロジェクトの識別子>       Application Insights 接続
│  ├─ モデル候補 12件                     Chat Completions・Responses
│  └─ Azure Language                     テキストPII検出・マスキング
├─ aif-<stem>-audio                       Foundryアカウント
│  ├─ proj-<stem>-audio                   Foundryプロジェクト
│  ├─ モデル候補 5件                      Live・Realtime・文字起こし
│  └─ Azure Speech                       Speech REST・Voice Live
├─ aif-<stem>-creative                    Foundryアカウント
│  ├─ proj-<stem>-creative                Foundryプロジェクト
│  └─ モデル候補 5件                      画像の生成・編集
├─ aif-<stem>-workflow                    Foundryアカウント
│  ├─ proj-<stem>-workflow                Foundryプロジェクト
│  └─ モデル候補 6件                      Embedding・Rerank・Decision
└─ di-<stem>                              Document Intelligence専用（FormRecognizer S0）
   └─ 事前構築済みモデル                 OCR・レイアウト解析
```

4つの Foundry アカウントに用途別のプロジェクトを1件ずつ作る。新しい Foundry ポータルでは、画面左上のプロジェクト一覧から対象の用途を選ぶ。プロジェクトの表示名は `services.projectDisplayName` に用途を添え、説明には `services.projectDescription` を使う。エンドポイントは `https://<FOUNDRY_RESOURCE>.services.ai.azure.com/api/projects/proj-<stem>-<用途>`。名前・ID・エンドポイントは `state/latest.json` の `outputs.foundryProjects` で確認する。 [Foundry ポータルの構成](https://learn.microsoft.com/azure/foundry/how-to/navigate-from-classic) · [プロジェクトのBicep定義](../../infra/modules/services/services.bicep)

モデル配備は親の Foundry アカウントに属する。プロジェクトの機能をポータルから操作する場合は、利用者に対象プロジェクトの権限を付与し、プライベート接続からアクセスする。language プロジェクトのマネージド ID には、親 Foundry の利用権限と Application Insights へのテレメトリ送信権限を付与する。Hosted Agents や業務用の接続は、用途が決まった段階で追加する。 [Foundry の構成](https://learn.microsoft.com/azure/foundry/concepts/architecture) · [プライベート接続](https://learn.microsoft.com/azure/architecture/ai-ml/architecture/baseline-microsoft-foundry-chat#ingress-to-foundry)

APIMは標準API定義のID・公開パスと `<API ID>-backend` というバックエンドIDを使う。Foundry向けAPIは `foundry` 項目の値 `foundryLanguage`、`foundryAudio`、`foundryCreative`、`foundryWorkflow` で接続先を選ぶ。テキストPIIはlanguageのCognitive Servicesエンドポイントを使い、APIMのマネージドIDにはlanguageのリソーススコープで `Cognitive Services Language Reader` を付与する。Claude Messagesの手動公開はlanguageのMessagesエンドポイントを使う。文書解析は基盤出力の `documentIntelligence` を使い、解析開始と結果取得を同じ専用リソースへ送る。 [Claudeの手動公開](claude-messages.md) · [モデル配備とAPIの対応](../reference/configuration/capacity/foundry.md) · [文書解析の契約](../reference/gateway/document-analysis.md)

APIMと管理VMから5つのリソースへの通信は、Private Endpointを経由する。5つのPrivate EndpointのIPをNSGの共通HTTPS規則の宛先に使う。documentのPrivate EndpointにはCognitive ServicesのPrivate DNSゾーンを関連付ける。Azure Firewallの外向き許可規則は外部サービス宛てを扱い、Application GatewayのWAFポリシーは公開パスに適用する。 [NSG定義](../../infra/modules/network/network-bindings.bicep) · [Firewallの外部宛先生成](../../scripts/deployment/helpers/firewall_destinations.py) · [WAFの用途別構成](../testing/waf-compatibility.md#用途別のポリシー構成)

## 容量だけを変更する

1. `modelDeployments[].foundry` で配備先を特定し、Azure Portal で対象アカウントのサブスクリプションとリソースグループを照合する。Microsoft Foundry ポータルでは、対応する `proj-<stem>-<用途>` を選ぶ。 [Microsoft Foundryポータル](https://ai.azure.com/)
2. **Manage** → **Quota** を開く。標準配備のTPM割当は **Token per minute** で、対象モデル・版・SKUの割当、残り枠と **Scope** を確認する。共有枠の場合は、他の配備や環境の利用分も含めて変更値を決める。現在値と変更値は環境別の保護記録に控える。 [クォータの共有範囲](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/quotas-limits#check-quota-management-scope)
3. 対象の詳細を開き、**Affiliated deployments using shared quota** で変更する配備名を照合する。**Actions** の鉛筆アイコンから容量を入力して保存する。モデル・SKUごとに、画面が示す単位と許容範囲に従う。 [Microsoftの割当変更手順](https://learn.microsoft.com/en-us/azure/foundry/how-to/quota#view-and-request-quotas-in-foundry-portal)
4. クォータ画面を更新し、配備の割当が指定した値になったことを確認する。Azure OpenAIの割当変更は反映に最大15分かかることがある。公開済みのAPIは同じ配備名で小さい合成要求を送り、応答を確認する。設定値、API疎通、負荷試験の結果は別々に記録する。 [反映時間とレート制限](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota#view-and-request-quotas-in-foundry-portal)

## 版変更・新規配備を明示する

共通手順に従い、環境のparams、基盤記録、対象Foundryと配備名を照合する。現在のモデル・版・SKU・容量と変更内容を保護記録に控える。
[モデル保守スクリプト](../../scripts/operations/model.py)は対象を一配備ずつ照合する。既定で計画を作成し、同じ引数に `--execute` を付けて反映する。

| 作業 | 対象と入力 | CLIの指定 |
| --- | --- | --- |
| 既存モデルの版変更 | 同じモデル名・形式・SKU で提供される GA 版を指定。運用中の容量と更新方針を保持 | `--intent update --model-version '<MODEL_VERSION>' --allow-version-change` |
| 異なるモデルを追加 | Foundry の候補に正式モデル名と配備先・形式を追加。標準の配備名は正式モデル名を使い、Microsoft 形式には予約語を避けるための別名を指定できる | `lifecycle.py capacity` で計画を確認してから `azd up` で配備 |

版変更・作成は一対象への PUT で行う。`create` は既存名の上書きを拒否する。SKU を変更する場合は、Azure で別配備に切り替える方法と Gateway への反映手順を個別に確認する。
非既定のdynamic throttling等、版PUTで安全な保持を表現できない設定がある場合は停止する。
版変更の計画では、基盤で確認した SKU と運用中の容量が引き継がれることを確認する。標準プロファイルで追加した候補や以前スキップした候補は、基盤を再実行したときに提供状況を判定する。単独の `--intent create` は検証済みの配備記録にある版・SKU が構築先で引き続き GA と確認できる場合に使う。新規配備容量には、Azure が返す対象 SKU の最小値を使う。

計画・要求受付・読戻し結果は、環境別`state/operations/`へ保護保存する。期限内の`Succeeded`と設定一致を確認する。同じ配備へのポータル操作とスクリプトの反映は時間を分ける。標準プロファイルで版を変更した場合は、基盤を再実行して `state/latest.json` に更新後の版を記録してから、Gateway と Portal を再配備する。

モデルの実配備だけでAPIの許可やPortal掲載が増えるわけではない。追加・版変更の採用時は
次の正本も確認し、必要な変更をローカル検査後のG→Pで反映する。

| 確認するもの | 正本・確認先 |
| --- | --- |
| 許可する配備名・操作・モダリティ | `apps/api-gateway/apis/`の対象API・profile |
| モデル別上限・契約の根拠 | `apps/api-gateway/model-capabilities.json` |
| Portalの表示・ガイド・試用 | API定義からの生成カタログと`apps/portal/lib/model-catalog.ts`等 |

新しいAPI方式や表示実装が必要なモデルは、その改修の検証を先に行う。モデル全種・全版を
追加する試験へ広げず、現在のAPI・Portalで扱える対象を選ぶ。
Gはモデル設定と実物を照合するが、その前にBroker・SQL等も処理するため、
不一致の負例を作るためにGを実行しない。

## 失敗・再開・元への復旧

応答不明・未完了・利用枠不足では変更値を反映済みと記録しない。変更要求は自動再送しない。
同じ配備IDと操作履歴を読み、進行中なら完了を待つ。要求が成功している場合は実物と正本を
照合し、再作成しない。`create`を重ねて既存資源へ上書きする復旧は使わない。

容量を戻す場合は、ポータルで対象配備の割当を記録した旧値に設定する。
旧版へ戻す場合は、記録した版が現在の SKU で引き続き GA として提供されていること、利用枠と API の互換性を確認する。`--intent update --model-version '<記録した版>' --allow-version-change` で計画を確認してから反映する。
成功状態・旧値・代表要求まで確認し、戻せない場合は現在値と残件を記録する。

手動で管理しているモデルを削除するときは、API の許可と Portal 掲載を先に止め、参照がなくなってから対象配備を Foundry の管理画面で削除する。標準候補を終了するときは、基盤の配備記録と Gateway・Portal の参照を合わせて見直す。既存配備を Azure で削除すると、基盤の再実行時に新規配備候補になることがある。

[Microsoftのモデル配備API](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/deployments/create-or-update?view=rest-microsoftfoundry-accountmanagement-2025-06-01)
と[容量更新API](https://learn.microsoft.com/en-us/rest/api/microsoftfoundry/accountmanagement/deployments/update?view=rest-microsoftfoundry-accountmanagement-2025-06-01)も参照する。
