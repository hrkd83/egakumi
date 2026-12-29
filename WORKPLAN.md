# 今後の作業計画

作業中に挙がった、後日取り組む課題を項番順に追記します。既存の項番は変えず、着手時と完了時に状態を更新します。実環境の値や検証記録はここに記載しません。

## 1. 構築の最終工程で `.local/` の保管先を配備し、必要なファイルを格納する

**状態　未着手（保管手順は文書化済み）**

ローカルPCと管理VMには、それぞれの端末で作成した配備・復旧記録が残ります。端末の故障や管理VMの再作成後も、同じ環境の再配備や撤去に必要な記録を復元できるようにします。

- [ ] 対象環境の撤去後も残る保管先を構築の最終工程で配備する。専用の Azure Blob Storage を候補とし、管理VMからの接続経路、読み書きの権限、暗号化、世代管理を設計する。
- [ ] 両端末の `.local/<environment>/` から、`params.local.json` と `state/` 内の必要な記録を選び、対象環境と配備履歴を照合して格納する。同名で内容が異なるファイルは現行版を確認するまで上書きしない。
- [ ] 秘密入力と証跡は配備記録と閲覧権限を分ける。秘密を含み得る一時生成ファイルやロックファイルは収集対象から除外する。
- [ ] 管理VMから保管した記録を読み戻し、原本との一致と、必要な権限を持つ人だけが復元できることを確認する。

関連手順は[第17章「構築記録を保管する」](docs/setup/17-verify-deployment.md#構築記録を保管する)を参照してください。

## 2. Azureリソースの命名と配置の判断基準を共通化する

**状態　仕様を記載済み**

- [x] [Microsoftの推奨略称表](https://learn.microsoft.com/ja-jp/azure/cloud-adoption-framework/ready/azure-best-practices/resource-abbreviations)からリソースの型に合う略称を選び、Azureの命名制約と照合する手順を定める。
- [x] [命名・配置仕様](docs/reference/configuration/parameters.md#構築時のリソース配置)に `svc`、`id`、`monitor`、`maint`、`nw` の役割と、複数のグループを使う機能の配置例を記載する。
- [x] [リポジトリ共通ルール](AGENTS.md#azure-リソースの命名と配置)と[開発ルール](DEVELOPMENT.md#その他の言語設定)から同じ仕様を参照し、人とAIが設計時とレビュー時に確認する。

## 3. 監査データの保存停止・滞留を判定する監視定義を整理する

**状態　常時無効だった2件の定義を整理済み。標準の監視への統合は項番6で実施中**

- [x] 常時無効のログアラート2件を構築定義と配備時の照合対象から外し、監視仕様と合成テストを更新する。
- [x] `CaptureBacklog` の30分間のメトリック監視と、アーカイブ失敗のログ監視を維持する。
- [ ] 項番6で、15分間の保存停止、保存が進む滞留、保存失敗の発報と復旧を区別して確認する。

## 4. 音声APIのモデル指定をFoundry直結時の仕様に揃える

**状態　未着手（現行の音声APIを維持）**

呼び出し元が Foundry の配備名を指定し、APIM は接続を集約します。APIM による固定モデルの指定や既定値の補完を解消し、モデル未指定時や不正な配備名の扱いも直結時の仕様に揃えます。

- [ ] [Live WebRTC](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/gpt-live-webrtc) はセッション作成時の `session.model`、[Live WebSocket](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/gpt-live) は `session.start` の `session.model` を呼び出し元が指定する。
- [ ] [Realtime WebRTC](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/realtime-audio-webrtc) は短期トークン発行時の `session.model`、[Realtime WebSocket](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/realtime-audio-websockets) は接続 URL の `model` クエリに配備名を指定する。
- [ ] 認証、短期トークンの保護、通話の所有者確認と監査を維持し、Portal と既存クライアントの移行手順を用意する。
- [ ] 合成入力で、配備名の指定・省略・誤指定時の要求と応答を直結時と比較する。接続開始から切断までの動作も確認する。

## 5. 通常配備の基準を現行の構築入力と資材に統一する

**状態　実装・合成試験済み（実環境での全工程の再適用は未検証）**

通常配備では `params.local.json` と今回適用する資材から目標の構成を決めます。前回の配備記録は監査・調査に残し、欠落や不一致だけで通常配備が止まる条件を外します。

- [x] 入力のスキーマ、対象のテナント・サブスクリプション・リソースグループ、所有範囲、権限、依存先を確認する。
- [x] APIM を起点に、現行資材と Azure の現物を比較して作成・更新・撤去の予定を示す。管理範囲内で資材から外れた定義やリソースは撤去し、範囲外の資源、共有先、保持対象のデータは保護する。
- [x] 共通認証などの一部だけを変更する場合は、影響のない API の再配備と利用者の所属変更を避ける。直前の同時変更を検出し、適用後に現物を照合し、通信の確認は[第17章の受入手順](docs/setup/17-verify-deployment.md)で行う。
- [x] 通常配備と中断した処理の再開を分ける。再開時に必要な記録を明示し、通常配備で過去の構成への復元を前提にしない。
- [x] APIM の旧認証からの移行で、Credential Broker の接続先が比較の片側だけに加わり、配備前に停止するケースを回帰試験に含める。
- [x] 合成環境で、初回、前回記録の欠落・不一致、手動変更、不要資源の撤去、対象外資源の保護、再適用時の差分ゼロを検証する。

## 6. 監視と通知を Azure Monitor の標準機能に統一する

**状態　ローカル実装・監視の合成試験済み（実環境での配備と受信は未確認）**

- [x] [第05章](docs/setup/05-build-infra.md#notification-foundation)で監視規則と運用担当者のアクショングループを配備する。宛先は `monitoring.operatorEmailAddresses` で管理する。
- [x] 管理操作の失敗を集約し、再試行で解消した事象と、保護設定の変更や重要な削除を区別する。証明書の期限や実行失敗を監視する。
- [x] [第07章](docs/setup/07-notification-recipients.md)で宛先を確認し、[第08章](docs/setup/08-notification-test.md)でメールの受信を確認する。受信待ちは基盤とアプリの配備条件から外す。
- [x] 初回配備と再配備での所有確認、通知先の照合、監視条件を合成試験で検証する。
- [ ] [受入試験](docs/testing/notification-alerts.md)で実際の評価、発報、復旧、受信を確認する。監査の保存先と保持設定を維持する。
