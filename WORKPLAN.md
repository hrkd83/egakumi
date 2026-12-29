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

**状態　未着手（リソース配置の見直しの最終工程）**

- [ ] 常時無効のログアラート2件を構築定義と配備時の照合対象から外し、監視仕様と関連する合成テストを更新する。
- [ ] Azure Monitorによる `CaptureBacklog` の30分間の直接監視、保存失敗の監視、日本語通知の15分間の保存停止・90分間の滞留・重複抑制・復旧判定を検証する。
- [ ] 資材の改修後に開発環境へ適用する。対象ルールと専用の読取権限を照合して整理し、残す監視と日本語通知の動作を確認する。

## 4. 音声APIのモデル指定をFoundry直結時の仕様に揃える

**状態　未着手（現行の音声APIを維持）**

呼び出し元が Foundry の配備名を指定し、APIM は接続を集約します。APIM による固定モデルの指定や既定値の補完を解消し、モデル未指定時や不正な配備名の扱いも直結時の仕様に揃えます。

- [ ] [Live WebRTC](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/gpt-live-webrtc) はセッション作成時の `session.model`、[Live WebSocket](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/gpt-live) は `session.start` の `session.model` を呼び出し元が指定する。
- [ ] [Realtime WebRTC](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/realtime-audio-webrtc) は短期トークン発行時の `session.model`、[Realtime WebSocket](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/realtime-audio-websockets) は接続 URL の `model` クエリに配備名を指定する。
- [ ] 認証、短期トークンの保護、通話の所有者確認と監査を維持し、Portal と既存クライアントの移行手順を用意する。
- [ ] 合成入力で、配備名の指定・省略・誤指定時の要求と応答を直結時と比較する。接続開始から切断までの動作も確認する。
