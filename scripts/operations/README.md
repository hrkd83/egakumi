# 通常保守のスクリプト

[運用手順](../../docs/operations/README.md) · [運用テスト](../../docs/testing/operations-tests.md)

現行資材で構築した環境のparamsと基盤の配備記録を使う。リポジトリルートで実行し、反映は`--execute`を明示する。計画と反映は別の結果として記録する。

| 入口 | 用途 | 計画時のAzure通信 |
| --- | --- | --- |
| `release.py` | `--component gateway/portal/all`で既存の個別配備を利用。単体は`--image-digest`で互換な旧版へ切戻し | なし |
| `sync_responses_catalog.py` | [Foundry の Responses 候補](../../docs/operations/foundry.md#responsesの一覧を同期する)を Broker と Portal に同期 | 配備、バックエンド、両アプリの設定を読む |
| `model.py` | config正本の一配備を`--name`と`--intent create/update`で選ぶ。容量はPATCH、版変更は追加の明示指定 | 現物を読んで比較する |
| `certificate.py` | `--stage check/renew/sync`で証明書用Container Apps JobとAppGW・公開TLSを確認する。期限前の更新は`--stage renew --rotate` | 既定計画は通信なし。実際の確認にも`--execute`を使う |
| `waf.py` | `--scope gateway/portal/all`で用途別のWAFを同期。既存Gatewayの[本文検査とSpeechの更新](../../docs/operations/platform-settings.md#gatewayのwafを更新する)は`--scope gateway`で`--manifest`を省略 | なし |
| `monitoring.py` | 既存アラート1規則の閾値を更新。アクショングループの宛先変更は `monitoring.notificationSettings` のない旧構成専用 | [監視設定の変更手順](../../docs/operations/platform-settings.md#監視通知先条件を更新しログを点検する)で対象を照合する |
| `link_notification_domain.py` | 検証済みの送信ドメインを専用ACSへ接続 | 所有とDNS検証4件、既存リンクを確認する |
| `import_notification_image.py` | 通常は[8-3](../../docs/setup/08-notification-delivery.md#notification-deploy)で固定版を自動的に取り込む。[イメージ消失時の復旧](../../docs/operations/japanese-monitoring.md#notification-image-recovery)には `--restore` を使う | 非公開ACRの所有と通信設定を確認する |
| `inspect_credential_connections.py` | 対象APIMのCredential Manager接続を確認する | 対象を確認してから、接続の一覧を読み取る |

`management_client.py` は構築時に管理VMへ配置する保守クライアントです。運用者本人の権限で `workspace-query` から保存ログを照会します。App・Jobのライブ取得とApp execには、対象に付与された期限付き特権を使います。SQLと監査Blobは構築済みの対象へ接続します。 [管理VMの保守手順](../../docs/operations/management-client.md)

```sh
python3 -B scripts/operations/release.py --config "$DEPLOY_PARAMS_FILE" --component all
python3 -B scripts/operations/release.py --config "$DEPLOY_PARAMS_FILE" --component all --execute
```

全入口の引数は`--help`で確認する。ソース・config・API定義の編集は、変更目的に合わせて手順どおり行う。例外の購読キーは基盤管理者がAzureポータルで発行・管理する。 [購読キーの運用](../../docs/operations/access-and-keys.md)

## OSSメンテナー向けの通知イメージ更新手順

通知処理の変更をマージした後、既定ブランチから[発行ワークフロー](../../.github/workflows/notification-image.yml)を実行します。成功した実行のコミットと出力先を確認し、[取り込み処理](import_notification_image.py)の `IMAGE_DIGEST` と直前の実行結果へのリンクを併せて更新します。固定版の更新をレビューしてマージすると、その資材を使う次回の[通知配備](../../docs/setup/08-notification-delivery.md#notification-deploy)から新しい版が適用されます。

## 保存と途中停止

- `common.py`が同じ環境の入力・所有記録を照合する。反映時は環境別のローカルロックを取り、このcheckoutでの同時運用を拒否する。別端末・Azure Portal等の同時変更まで防ぐロックではない。
- 子のAzure CLIにも応答本文のファイルログを無効化する環境設定を継承する。認証・secret作成の結果をCLI内部ログへ残さず、呼出元のメモリーと指定した保護保存先だけで扱う。
- 記録は`.local/<environment>/state/operations/`、秘密は同じ環境の`secrets/`で保護する。ディレクトリ700・ファイル600とし、秘密を標準出力・コマンド引数へ渡さない。
- キー・secretの再生成等は応答不明で自動再送しない。変更要求済み・保存済み・認証未確認等を記録し、同じ生成処理を重ねる前に対象と記録を確認する。
- ETagを提供するAPIでは条件付き更新する。APIが提供しない場合の直前比較は、外部操作との原子的な競合防止を保証しない。現物読戻しと、他の保守を同時実行しない前提を守る。
- `applied`や`completed`はスクリプトの工程完了である。新規サインイン・本人接続・業務API・通知受信等、手順に指定する受入まで自動的にPASSへ変えない。

初回は[共用基盤を構築](../../docs/setup/05-build-infra.md)し、[構築結果](../../docs/setup/06-verify-infra.md)、[送信ドメインのDNS](../../docs/setup/07-notification-dns.md)、[日本語の監視通知の配備](../../docs/setup/08-notification-delivery.md)を終えてからアプリを個別配備する。利用終了の撤去は`azd down`で行う。通常保守のために基盤全体を作り直さない。
