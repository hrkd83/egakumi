# WAF・外向き通信・監視・容量を変更する

[共通確認](common.md) · [API変更](apim.md) · [運用テスト](../testing/operations-tests.md)

構築済み環境の設定を、目的の資源・項目に限定して変更する。初期構築の
`azd up`・`azd provision`や、全VNet・全ポリシーの作り直しは使わない。
変更前の実設定、入力の正本、戻す値、確認する正常要求と拒否条件を先に決める。
机上確認・ローカル回帰・実環境での反映結果は分けて記録する。

| 作業 | 既存の入口 | 正本・確認先 |
| --- | --- | --- |
| GatewayのWAF本文検査・誤検知 | `scripts/operations/waf.py` | [本文検査の正本](../../apps/api-gateway/waf-input-contracts.json)、WAF manifest、対象パスの実ポリシー |
| 5 NSGの通信範囲・優先度 | 対象の規則に限定した操作を決める | [共通採番と規則の用途](network-security-groups.md)、params、基盤の配備記録 |
| APIバックエンド追加に伴う外向き許可 | Gateway個別配備（G） | API定義、対象Firewall規則、APIM実設定 |
| 通知先・監視条件 | `scripts/operations/monitoring.py` | params・対応Bicep、実通知設定・条件・ログ |
| 監視ダッシュボード | [第17章の個別配備](../setup/17-deploy-dashboard.md) | 参照先、SKU とスケール設定、[日次点検の表示](azure-monitor.md#daily-health) |
| AppGW・Container Appの容量 | 対象資源の構成／スケール画面 | 対応config／Bicep、実設定・revision・稼働状態 |

実ID、宛先、本文、実測結果、設定の保存物は保護した環境別領域へ置く。
変更要求の応答が不明なら、現在状態と進行中の操作を読んでから再開する。
保存済み成功JSONだけで今回の反映を成功にせず、古い設定を資源全体へ
一括上書きして切り戻さない。

## GatewayのWAFを更新する

初回構築では基盤のBicepと[Gateway個別配備](../setup/15-deploy-gateway.md)が同じ本文検査方針を適用する。既存環境でWAFを更新する場合は、既存のWAF保守CLIを使う。環境別の入力項目の追加、Entraアプリの再作成・編集、認証情報の更新、APIM・Foundryの再配備は不要。外部管理のWAFは変更しない。

[`azd up`の定義](../../azure.yaml)は共通基盤の`provision`と前後のフックを実行する。Entraアプリは自動作成しない。公開入口や本文監査も更新対象となり得るため、既存接続の維持が条件のときは一括再配備を避ける。

1. [共通確認](common.md)に従い、現在のソース版、ポリシー設定、関連付け、公開パス、バックエンド、書換規則を保護領域に記録する。認証用ID、公開URL、戻り先URLは維持する。
2. リポジトリのルートで計画を作る。計画時にはAzureへ照会しない。

   ```sh
   python3 -B scripts/operations/waf.py --config "$DEPLOY_PARAMS_FILE" --scope gateway
   ```

3. `state/operations/`の計画と[用途別のWAF設定](../testing/waf-compatibility.md#受付容量と検査範囲)を手順1の現物と照合する。対象9用途のうち公開中の経路で`requestBodyCheck=false`を予定し、Speechの音声認識と音声合成は既存の`g-speech`を共有する。`--manifest`を指定した場合はSpeechを同期しないため、ここでは指定しない。

   **経路や関連付けが既定と異なる場合は実行を止める。** 保守CLIは必要に応じてポリシーを作成し、App Gatewayの経路も更新する。Gatewayの同期対象全体で用途別ポリシーが既に存在することを確かめる。受信設定、パスと優先順、関連付け、バックエンド、書換規則に変更が必要な場合や、手動変更や他の経路との共用がある場合は、影響を確認するまで進まない。
4. 更新中の切断を避けるため、利用のない時間帯を選ぶ。実行直前にSSE、WebSocket、通話、アップロードなどの継続中の通信と、並行するApp Gateway更新がないことを確認する。通信が続いている場合は自然な終了を待つ。既存の公開経路を撤去したり、WAFを解除したりせず、そのまま反映する。

   ```sh
   python3 -B scripts/operations/waf.py --config "$DEPLOY_PARAMS_FILE" --scope gateway --execute
   ```

5. 更新中と更新後は、接続の切断・再接続、5xx、バックエンドの正常性を監視する。構成変更中の無切断は保証できない。対象ポリシーを読み戻し、Prevention、本文検査、個別除外、経路の関連付けを確認する。外部管理WAFやWAF無効構成によるスキップは反映成功に数えない。[配備後の受入](../testing/waf-compatibility.md#配備後の受入)に加え、Portalのサインイン、本人接続、ストリーミングの開始から終了までを確認する。

データ用ポリシー、Speech用ポリシーの順に反映するため、途中で失敗した場合は一部だけが更新されている可能性がある。追加の書込みを止め、進行中の操作を確認し、対象ポリシーと経路を一つずつ読み戻す。

切り戻すときは、手順1の記録と現在の設定を比べ、変更したポリシーの該当箇所だけを戻す。本文検査と以前の項目別除外、Speechの管理規則と追加の遮断規則を組にして復元する。変更前のソース版での反映を検討する場合も、旧版のCLIはSpeechを自動復元しないため、対象と経路を個別に照合する。復元後も手順5を実施する。

## WAFの誤検知を直す

既存のデータ用ポリシーについて、正常入力が誤って拒否された原因を直す。
入口は[WAF保守CLI](../../scripts/operations/waf.py)、データ項目の正本は
[入力契約](../../apps/api-gateway/waf-input-contracts.json)である。
GatewayとPortalでは本文の形とCookieの扱いが異なるため、
[互換性と適用範囲](../testing/waf-compatibility.md)も確認する。

1. 対象ホスト・APIパス・時刻と、WAFの実際の検出ルールを照合する。
   匿名401、APIMの入力拒否、バックエンド障害をWAF誤検知として扱わない。
   本文やCookieをまとめてログから取得せず、合成した最小入力で原因を確認する。
2. 対象profileと、そのprofileを共有する全パスを確認する。入力契約を修正し、
   `python3 -B scripts/validation/waf_contracts.py --write` で
   [manifest](../../apps/api-gateway/waf-data-exclusions.json)を再生成する。
   差分の `matchVariable`・`selectorMatchOperator`・`selector`・
   `ruleGroupName`・個別`ruleId`を照合し、共有する全パスへの影響を判断する。
3. 全体のPreventionを解除したり、ルール群全体を無効化したりしない。
   異常スコアの最終判定ルールを除外して通す方法も使わない。
   本文検査が無効な経路では、本文用の除外を追加せず、URIやヘッダーの規則とAPIMの処理を調べる。
4. 対象のローカル回帰と差分確認を行い、[WAFの更新手順](#gatewayのwafを更新する)に沿って計画する。
   既存のGatewayデータ用ポリシーだけを扱う場合は、計画・実行の両方で
   `--manifest apps/api-gateway/waf-data-exclusions.json` を追加し、Speechの同期を省く。
   Portalのデータ用ポリシーだけを扱う場合は、対象を確認して `--scope portal` で計画する。
5. 計画したprofile・パス・除外を確認し、同じ入力で実行する。

manifestの適用対象はデータ用ポリシーとその経路に限る。
認証・Speech・文書アップロード用の固定ポリシーは対象外である。予定外の差分があれば停止する。
ETag競合・未完了時も、ポリシーやAppGWを削除して再作成しない。

反映後は実除外とパスの参照先を読み、元の正常合成入力が通ること、
同じパスの関係する攻撃入力が引き続き拒否されること、対象外の代表要求が
変わらないことを確認する。403だけで拒否原因を確定せず、必要なWAF記録を
照合する。過去のWAF要求全件を再送する必要はない。

戻す場合は今回変更した入力契約だけを旧値へ戻してmanifestを再生成し、同じscopeとオプションで計画・反映する。
実除外・経路と正常／拒否を再確認する。旧資源JSON全体の復元で、他の変更を消さない。

## AppGW後段のTLS検査を検証する

新規構築では [Firewallの中間CAとApp Gatewayの公開ルート](../reference/configuration/config-options.md#firewallのtls検査を準備する) を準備します。App Gatewayの両方のプローブがHTTPS443を使用することを確認します。Portalのプローブ確認は本体配備後に行います。

App Gatewayのバックエンド、Firewallの中間CA、NSG、APIM／ACAの受信設定を同じ経路として照合します。運用時にその経路やCAを変更する場合は、対象設定を保護領域へ保存し、確認と切戻しの順序を決めてください。

Azure反映後は、通常API、SSE、WebSocket、MCPと、Portalのヘルス・サインインをテスト環境で確認します。Firewall処理の対象FQDN、TLS検査、IDPSの結果、およびTLS検査用ログのURL列が除去されることを読み戻します。

## APIバックエンドに必要な外向き許可を追加する

対象は、API定義に登録する外部バックエンドの固定TLS宛先である。
[公開処理](../../apps/api-gateway/deploy/api_publication.py)は、APIM送信元の
HTTPS／443・FQDN許可を既存Firewall規則へ追加する。
任意サブネット、任意ポート、全インターネットを許可する入口ではない。

許可先はAPIの`backendUrl`・操作別の下流設定・本人情報取得設定から生成します。`allow-apim-approved-services` は、APIM送信元・HTTPS443・TLS終端なしで、証明書検証用の `oneocsp.microsoft.com` と生成した宛先に適用します。

1. 許可されたバックエンドのFQDN、APIパス、操作、認証方式、正常応答を決める。
   `backendService: external`・`backendUrl`等を既存のAPI定義契約に合わせる。
   接続先URLへsecretやtokenを埋め込まず、IPやワイルドカードへの置換で広げない。
2. 現在採用中のAPI定義一覧に変更対象を加える。既存APIやProduct所属を
   意図せず外さず、認証・購読・操作の制約・既存バックエンドを保持する。
   新しい認証方式やAPIの実装を、この通信許可の作業だけで追加できると扱わない。
3. 対象Firewallの`rcg-egress` → `allow-apim-egress` →
   `allow-apim-approved-services`と、元の許可先・送信元・HTTPS／443、他の規則を保存する。
   基盤再配備の準備では通信境界を検証し、構築後に加えた宛先も生成ARM入力へ
   大文字・小文字を区別せず重複を除いて保持する。公開paramsへは転記しない。
   管理VM、Portal、DNS、他用途の許可を変更対象へ含めない。
4. [Gの計画・実行](common.md#計画してから個別に反映する)を行う。
   計画内の追加FQDNとAPI一覧を確認する。GはBroker・CM・SQL等も扱うため、
   それらに未確定の差分があれば一緒に反映しない。
5. Firewallの追加宛先と目的外設定の保持、実APIの接続先・認証・公開状態を読む。
   新バックエンドへの小さい認証付き要求、未認証拒否、既存APIの代表要求を確認する。
   下流の権限不足をFirewall許可の成功・失敗だけで説明しない。

公開処理は最新ETagで既存規則へ宛先を追加し、読戻しで保持を確認してから
API公開へ進む。途中で失敗しても追加許可が既に反映された場合がある。
現在のFirewall・配備履歴・APIを確認し、同じ定義で再開する。

元へ戻す場合は、既存APIの変更なら旧バックエンド定義をGで反映する。
専用APIを追加した場合は、その公開・Product所属・API自体の回収対象も確認する。
定義から省いただけでAPIやFQDNが自動削除されるとは扱わない。
今回の追加FQDNを他のAPIが使っていないことを確認した後、Azure Portalの
対象Firewall Policy → Rule collection groupsで、そのFQDNだけを取り除く。
現行の他の宛先・規則を保持し、旧バックエンドと既存APIの正常要求を再確認する。

## 監視通知先・条件を更新し、ログを点検する

[Azure Monitor](azure-monitor.md)の規則は `ag-<stem>-ops` に通知します。宛先は環境の全規則で共通です。変更時にメールアドレスの確認依頼が届く場合があるため、配備前に受信担当者と調整します。

1. 共通手順で対象環境を確認し、監視対象・通知先・条件・有効状態・評価間隔・通知経路の変更前の設定を保護保存します。
2. 宛先を変更する場合は、保護されたparamsの `monitoring.operatorEmailAddresses` に受信に合意した宛先を設定します。対象のグループと変更する受信者を計画で照合してから `--execute` で実行します。

   ```sh
   python3 -B scripts/operations/monitoring.py --config "$DEPLOY_PARAMS_FILE" \
     --action recipients --action-group ops
   python3 -B scripts/operations/monitoring.py --config "$DEPLOY_PARAMS_FILE" \
     --action recipients --action-group ops --execute
   ```

   メール受信者には入力順に `operator-0` からの名前を付け、共通アラートスキーマを有効にします。既存の通知方法を保持し、購読解除済みの受信者の名前や形式が変わる場合は変更前に停止します。受信者の意思と登録状態を確認してください。操作自体は受信試験を行いません。

3. 閾値は対象一規則を選び、config正本または対応するBicepの採用値も合わせる。
   例えば取り込み量は参照configの`monitoring.appInsightsIngestionWarningGb`を更新し、
   以下の`90`を今回の採用値に合わせる。これは単一の静的条件の閾値だけをPATCHし、
   scope、KQL、集計、評価間隔、severity、有効状態を保持する。

   ```sh
   python3 -B scripts/operations/monitoring.py --config "$DEPLOY_PARAMS_FILE" \
     --action threshold --rule-kind log --rule appi-ingestion-high --threshold 90
   python3 -B scripts/operations/monitoring.py --config "$DEPLOY_PARAMS_FILE" \
     --action threshold --rule-kind log --rule appi-ingestion-high --threshold 90 --execute
   ```

   対応する既存metric規則は`--rule-kind metric`で選ぶ。未知の規則、複数条件、
   対象scopeが異なる規則へは適用しない。計画・要求・読戻しの結果は
   環境別`state/operations/`へ保護保存する。ETagが返れば条件付き更新を行い、
   返らないAPIでも直前比較と全設定の読戻しを要求する。後者は外部操作との原子的な
   競合防止ではないため、同時保守を避ける。空・不正ETagを無視して実行しない。
4. 保護記録で通知先・閾値・目的外設定の保持を確認する。宛先を変更したら[第07章](../setup/07-notification-recipients.md)で登録状態、[第08章](../setup/08-notification-test.md)で実際の受信を確認する。閾値を変更したら[監視の受入試験](../testing/notification-alerts.md)で規則の評価を確認する。
5. 対象LAWのLogsで、今回の代表要求の時刻と所有資源に限定して件数・最終時刻等を読む。
   条件が使う実テーブルと権限も確認する。要求本文・query・秘密をまとめて取得しない。

例えばAppGWのアクセス到達を点検する場合は、対象資源IDを保護した作業票から
設定し、短い期間の集約だけを使う。

```kusto
AGWAccessLogs
| where TimeGenerated > ago(15m)
| where _ResourceId =~ '<APPLICATION_GATEWAY_RESOURCE_ID>'
| summarize Rows=count(), Latest=max(TimeGenerated)
```

0件・照会失敗・取り込み待ちを区別する。監査Storageへの到達は、診断設定に加えてLAW変換、exportとStorageの各経路で確認する。企業の共通監査はその所有者と経路を確認する。 [ログの保存経路と受入](../testing/log-privacy.md)
WAF／API／Portalの代表要求を共用し、ログ生成のために大量の障害要求を送らない。
通知の試験と、監視クエリの評価は別に記録する。

切戻しでは、正本の通知先や条件を保存した旧値へ戻し、宛先と閾値をそれぞれ上記の手順で計画・反映する。対象外の設定と有効状態を保持し、最終値と通知経路を確認する。
監査保持、WORM、export、DCRの変換内容は、この条件変更に含めない。

## AppGW・Container Appの容量を調整する

容量調整は、負荷試験や可用性保証とは分ける。小さい正常要求と設定の反映を
確認し、最大負荷を発生させたり、常時必要なレプリカを0へ落としたりしない。

| 対象 | Azure Portalの入口と変更する値 | 継続採用する正本 |
| --- | --- | --- |
| Application Gateway | 対象資源のConfigurationで、既存autoscaleの最小／最大だけを調整 | paramsの `capacity.applicationGateway.minInstances`・`maxInstances` |
| Broker Container App | paramsを変更し、`operations/release.py --component gateway`で計画・反映 | paramsの `capacity.credentialBroker.minReplicas`・`maxReplicas` |
| Portal Container App | 同じ画面で最小／最大レプリカを調整 | `apps/portal/deploy/application.bicep`の`template.scale`。専用のconfigキーはない |

1. 現在の値、SKU／workload profile、稼働revision・digest、公開ヘルスと
   切戻し先を記録する。変更後も最小値が最大値を超えないことを確認する。
2. 代表となるBrokerはparamsの `capacity.credentialBroker.minReplicas`・`maxReplicas` を変更し、`scripts/operations/release.py --component gateway --config "$DEPLOY_PARAMS_FILE"`で計画、`--execute`で反映する。他の対象も1資源の予定した容量だけを変更する。SKU・ゾーン・
   リスナー・WAF・バックエンド・認証・新しいscalerを同時に変更しない。
3. 実設定、処理の終了、ヘルスと代表要求を確認する。Container Appでは
   スケール設定の変更で新revisionが作られるため、稼働revision・digestと
   トラフィックの向き先も確認する。限度値の反映を、実際のscale-out実測と混同しない。
4. 継続採用する値は表の正本へ反映する。PortalのGUI変更だけを残すと次回Pで
   Bicepの値へ戻るため、正本も修正するか、今回限りの変更を旧値へ戻す。
   Brokerの設定反映にGを使う場合は、容量以外の工程も含む計画を確認する。
5. 戻す場合は同じ正本と入口で容量だけを旧値へ戻し、正本・実設定・revision・正常要求を
   再確認する。古い資源JSON全体をPUTして他の保守内容を巻き戻さない。

変更または切戻しの後は、[第17章](../setup/17-deploy-dashboard.md)の計画で表示基準を確認する。差分があれば反映し、ダッシュボードの上下限と実際の設定を照合する。

AppGWのautoscaleとContainer Appのrevision変更は、
[AppGWのスケーリング](https://learn.microsoft.com/en-us/azure/application-gateway/application-gateway-autoscaling-zone-redundant)、
[Container Appsのスケール設定](https://learn.microsoft.com/en-us/azure/container-apps/scale-app)を参照する。

## 作業を共用する

バックエンド変更とその外向き許可は同じGで反映する。WAF修正の正常／拒否、
監視ログ点検、変更対象外の代表要求は、同じ要求を実施票へ対応付けて共用できる。
待機中は読取と記録を進め、同じ環境への更新を並行実行しない。
各業務のために環境を再構築せず、試験用の設定変更は最後にまとめて確認・回収する。

## APIMのAPI定義

AzureポータルのAPIMで、API説明・仕様・認証条件・公開URLを確認します。初回配備時の説明は公開契約から生成し、Productと購読要件、操作・上限・モデル、CMの接続条件を示します。

公開接続には、APIの説明とruntime URIに記載された`https://`／`wss://`を使います。購読キーとCM接続セッションはTLSで保護された公開URLへ送信してください。

MCPは、標準同期でAPIの説明・接続先が掲載されても、仕様Downloadが提供されるとは限りません。実tool定義は認証後の`tools/list`で確認します。RESTのOpenAPIが取得できたことを、MCPの仕様ファイルも取得できるという意味には扱いません。
