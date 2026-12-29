# egakumi AI Gateway Portal

egakumiのAIモデルとツールAPIのガイドを確認し、Microsoft Entraでサインイン後、各APIの「試す」で本人のEntraアクセストークンと購読キーを選択できます。

## できること

| 機能 | 利用できる内容 |
| --- | --- |
| Model Gateway | テキスト生成、埋め込み、画像生成、音声STT/TTS、リアルタイム音声、リランク、意思決定 |
| Tool Gateway・REST | Microsoft Graph /meによる本人プロフィール取得、PII Redaction、Document Analysis |
| Tool Gateway・MCP | PII Redactionの接続・ツール照会・実行 |

モデル・ツールの詳細ページには「使い方ガイド」「API仕様」「試す」を用意しています。入力や選択に応じた要求例・組み込みコード例と、実APIの応答を確認できます。利用できるモデル・操作・入力上限は、配備したAPI定義と画面の案内に従います。

Responses の候補は [Foundry の実配備から同期](../../docs/operations/foundry.md#responsesの一覧を同期する)します。出力上限が不明なときは要求から `max_output_tokens` を省略します。Chat などの掲載候補には[Foundryの能力表](../foundry/model-capabilities.json)と配備結果を使います。公開パスと要求サイズは[GatewayのAPI定義](../api-gateway/apis/)に従います。画面・送信例・実行処理で使うテキスト出力項目、埋め込み次元、画像品質は[Portalの入力仕様](lib/model-request-options.ts)にまとめ、Portalイメージに同梱します。入力仕様だけを更新するときにAPIMの再配備は不要です。

FLUX.2の画像生成では、flexとproで公開パスが異なります。PortalはFoundryの能力表にある `operationModels` から配備名と操作の組み合わせを取得し、コード例と「試す」で[同じ生成用パス](lib/image-routes.ts)を使います。画像編集は独立した操作としてカタログに掲載し、画像生成の選択肢には含めません。

Model Gatewayのリアルタイム音声は、次の4シリーズで案内します。WebRTC対応モデルは初回にWebRTCを選び、WebSocketのみ対応するモデルはWebSocketを選びます。利用者が明示的に選んだモデル・接続方式はシリーズごとに保持し、各ページには公開APIが対応する選択肢だけを表示します。

| シリーズ | 詳細ページ（日本語） | 用途 |
| --- | --- | --- |
| GPT-Live | `/ja/models/realtime/gpt-live` | 聞きながら話す全二重の音声会話 |
| GPT Realtime | `/ja/models/realtime/gpt-realtime` | 音声を直接理解して応答。通常・miniを同じシリーズで選択 |
| Voice Live + GPT | `/ja/models/realtime/voice-live-gpt` | Azureの音声認識・GPT・音声合成を連携。現行の会話モデルは`gpt-6.1-sol` |
| GPT Live Transcribe | `/ja/models/realtime/gpt-live-transcribe` | マイクの音声を継続して文字起こし。AIの音声応答は返さない |

旧リアルタイム音声の`openai`詳細URLはGPT Realtimeへ、`azure-ai-speech`詳細URLはVoice Live + GPTへ案内します。シリーズの分類は表示・選択用であり、APIの提供元ID・接続契約・利用権限は各APIの定義に従います。

Azure SpeechのTTSは「読み上げ（TTS）」→「試す」で、日本語の標準Neural音声7種から選べます。同じ文章で声を変えて生成し、返ったWAVを再生して比較します。音声を変えると以前の生成結果を消し、選択した音声名をSSMLとコード例にも反映します。[Microsoftの音声一覧](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/language-support?tabs=tts)

リアルタイムの「試す」では、GPT Realtimeは10音声、Voice Live + GPTは同じ日本語7音声から選べます。声は接続前に選び、変更するときは接続を終了してから再接続します。GPT-Liveは現在の公開契約で確認したMarinを使用し、文字起こし専用シリーズには声の選択を表示しません。UIで選択できることと、実サービスで音声を生成・聴取できたことは分けて確認します。[Realtimeの音声](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/realtime-audio-webrtc)、[Voice Liveの音声合成](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live-how-to#audio-output-through-azure-text-to-speech)

Hosted Agent APIとA2Aは準備中です。画像編集はGateway APIで提供し、Portalの実行パネルには含めていません。金額に基づく利用上限とGraph認証完了のプッシュ通知は未対応です。

## 使い始める

1. 配備先の`https://portal.<domain>`を開き、許可されたEntraテナントのアカウントでサインインします。
2. Model GatewayまたはTool Gatewayで対象を選び、「試す」を開きます。「試すときの認証方式」で「Entra アクセストークン」か「購読キー」を選びます。
3. Entraでは本人の接続を使います。接続を求められた場合は「Microsoftで接続」または「再認証」を選び、Portalと同じアカウントを使います。購読キーの場合は、そのAPIに使えるキーを入力します。
4. 画面で入力・設定した内容を実行し、応答を確認します。購読キーが拒否された場合、PortalがEntraへ切り替えて再送することはありません。

### 「試す」で購読キーを使う

キーは開いている試用画面のメモリだけで使います。入力の消去、認証方式の切り替え、ページの再読み込みで消去します。Portalにキーを登録する操作はありません。API用のEntra接続がなくても、Portalのサインインと対象APIを利用できる購読キーがあれば試せます。ガイドのコード例は各例に記載された認証方式で使います。

- Microsoft Graphでは初回に `409 ConnectionRequired` が返ったら「別のタブでサインイン」からPortalと同じアカウントで認証・同意し、元のタブで「接続を確認して Graph を再試行」を選びます。本人と一致する `/me` の結果を表示します。同じ画面・同じキー・同じPortalログインでの次の取得では、有効な本人接続を再利用し、必要な更新をサーバーで処理します。
- 文書解析は結果の取得まで、リアルタイム音声は通話の停止まで同じ認証方式と購読キーを使います。キーの変更や消去で、以前の文書解析の参照は使えなくなります。

音声会話は利用者が開始し、マイクの許可・ミュート・停止を操作します。ファイルを使う機能は、画面に表示された対応形式とサイズ内のファイルを選びます。APIの実行には利用料金が発生する場合があります。

ルート`/`はブラウザーの優先言語に応じて表示し、一致しなければ日本語へ進みます。主な画面は`/ja/models`・`/ja/tools`で、英語では`/en/…`を使います。画面右上でも言語を切り替えられます。

### 購読キーの接続テスト

サインイン後、ヘッダーの「購読キーをテスト」（狭い画面では鍵アイコン）から単発の接続確認を開きます。Responses または Microsoft Graph を選び、手元の購読キーを入力して「接続をテスト」を押します。送信時に入力欄は空になり、Portal はキーを保存しません。

Responses は公開カタログの対応モデルに短いテスト入力を送ります。Microsoft Graph を選ぶと、Portal が購読キーで本人の `/me` を要求します。

Graph が `409 ConnectionRequired` と有効な認証案内を返したら、「別のタブでサインイン」を開き、Portal と同じ Microsoft アカウントで認証してください。完了画面が出たら元のタブに戻り、「接続を確認して Graph を再試行」を押します。Portal は認証した本人を照合して `/me` を一度再実行し、本人のプロフィールを取得できた場合に HTTP 200 を表示します。プロフィールの内容は画面に表示しません。 [Graph の本人接続手順](../../docs/reference/identity/credential-manager-login.md)

購読キーは認証中だけ元のタブのメモリに保持します。Portal の DB には本人のセッションに結び付けた短命の認証取引を暗号化して保存し、再実行前に消費します。タブを閉じた場合や取引期限が過ぎた場合は、購読キーをもう一度入力してテストを開始してください。

## 認証・権限とデータの扱い

API試用が有効な環境では、Portalのサインイン時に同じ本人の `Gateway.Invoke` トークンを取得し、そのログインセッションに結び付けます。試用の接続情報がない既存セッションや、再認証が必要な場合は、試用画面から接続できます。Entraを選んだ場合はGatewayのOBOでGraphに接続します。購読キーの場合はCredential Managerで接続し、本人接続と更新中の情報をPortalのSQLに暗号化して保存します。PortalのSQLには利用者とログインセッション、暗号化済みの試用資格情報を保存します。文書・生成内容・マイク音声をPortalのSQLには保存しません。

## Azureへ導入・更新する

新規導入は基盤、Entraのフェデレーション資格情報登録、Foundryモデル、Gateway、Portalの順です。Portal配備では管理VMでイメージを作り、文書解析・通話の暗号化された操作情報を扱う [SQL 013](sql/013_subscription_operation.sql) を含むSQL初期化ジョブの完了後に認証と試用のContainer Appを配備します。 [Portal配備手順](../../docs/setup/16-deploy-portal.md)

更新・再試行は構築に使用したparamsとstateで、リポジトリのルートから計画を確認して実行します。

```sh
python3 -B scripts/deployment/deploy_portal.py --config "$DEPLOY_PARAMS_FILE"
python3 -B scripts/deployment/deploy_portal.py --config "$DEPLOY_PARAMS_FILE" --execute
```

## ローカルで起動する

Node.js 24とDocker Engine・Composeを用意します。[ローカルUI・SQL試験の準備](../../docs/testing/portal-local-auth.md)に従い、`.local/<environment>/portal/runtime.env`と同じ環境のSQL管理用設定を作成します。launcherから保護した設定を子プロセスへ渡します。Entraへの実サインインとBearer認証はAzureへ配備した開発環境で確認します。

準備後、`DEPLOY_PARAMS_FILE`と絶対パスの`DEPLOY_LOCAL_DIRECTORY`を設定して、リポジトリ直下から実行します。

```sh
PORTAL_LOCAL_SQL_ENV_FILE="$DEPLOY_LOCAL_DIRECTORY/secrets/portal-local-sql-admin.env" \
  docker compose --env-file "$DEPLOY_LOCAL_DIRECTORY/secrets/portal-local-sql-admin.env" \
  -f apps/portal/compose.local.yml up -d --wait
npm --prefix apps/portal ci
python3 scripts/portal_local/run_portal_local.py --config "$DEPLOY_PARAMS_FILE" \
  --admin -- npm run db:bootstrap-local
python3 scripts/portal_local/run_portal_local.py --config "$DEPLOY_PARAMS_FILE" -- npm run dev
```

[日本語画面](http://localhost:3000/ja)または[英語画面](http://localhost:3000/en)を開きます。`db:bootstrap-local`は開発専用のローカルDBと実行用権限を用意し、Azure SQLを変更しません。

アプリは起動した端末で`Ctrl+C`、SQLは上のComposeコマンドの`up -d --wait`を`stop`へ置き換えて停止します。停止してもローカルDBのデータは保持されます。開発用設定やローカルSQLの資格情報はGitへ登録せず、Azureへコピーしません。

## 開発・テスト・保守

コーディング規約・TSDoc・テストの共通ルールは[DEVELOPMENT.md](../../DEVELOPMENT.md)、Portal固有の開発ルールは[AGENTS.md](AGENTS.md)を参照してください。`apps/portal`でローカル検査を実行します。

```sh
npm test
npm run lint
npx tsc --noEmit
npm run build
npm audit
```

SQL統合試験には専用のローカルSQLと追加設定が必要です。[共通の実行方法](../../DEVELOPMENT.md#テストの実行方法)を参照してください。実環境の受入条件・結果は[動作テスト仕様書](../../docs/testing/integration-tests.md)、資材の構築・更新・撤去の確認は[構築テスト仕様書](../../docs/testing/construction-tests.md)で管理します。

| 確認したいこと | 参照先 |
| --- | --- |
| 公開API、モデル・音声の契約 | [プラットフォーム仕様](../../docs/reference/architecture/platform.md)、[API定義](../api-gateway/apis/)、[出力上限](../foundry/model-capabilities.json) |
| 本人接続の保存・更新・失効 | [試用の認証実装](lib/api-auth/) |
| 文書解析の対応形式・制約 | [Document Intelligence仕様](../../docs/reference/gateway/document-analysis.md) |
| 生成応答・SSEの保護上限 | [応答処理](lib/model-response.ts)、[ストリーム処理](lib/model-stream.ts)、[関連テスト](tests/model-stream.test.ts) |
| 音声の送信・再生とHTTP／WebSocket窓口 | [音声クライアント](lib/realtime-client.ts)、[中継処理](lib/realtime-relay.ts)、[Portalサーバー](scripts/serve-portal.ts)、[関連テスト](tests/realtime-relay.test.ts) |
| 入力上限・WAV形式 | [モデル入力](lib/model-request.ts)、[音声入力](lib/speech-request.ts)、[音声の関連テスト](tests/speech-gateway.test.ts) |
| 依存・表示素材 | [package.json](package.json)・[lockfile](package-lock.json)、[CSSの出典](styles/README.md)、[提供元ロゴ](public/brand/providers/README.md) |
