# 公開情報の混入検査

ローカルでは公開情報の混入を広く検査し、GitHub Actionsでは変更した追跡ファイルに含まれる明確な秘密鍵・既知トークンを検査します。どちらも[AGENTS.md](../AGENTS.md)の保存・公開境界と、差分の内容確認を補助するものです。

このチェックアウト内で実際の企業・環境情報を保存できるのは、直下の`.local/`と`.azure/`だけです。ソース・公開記録・配布物へ持ち込まず、この2領域もGitへ登録しません。その他のignore対象や作業記録へ保存許可を広げません。

## ローカルの検査

Python 3.11以上とGit 2.37以上が必要です。外部パッケージは不要です。clone直後にフックを有効にします。

```sh
python3 -I -B scripts/install_git_hooks.py
git config --local --get core.hooksPath
# .githooks
```

フックはcloneだけでは有効になりません。各cloneで設定します。既存の独自フック・hooksPathがある場合は上書きせず停止するので、管理者と統合してください。

| タイミング | 対象 |
| --- | --- |
| pre-commit | ステージされたファイルの実際のバイト列、著者情報、参照名、作業ツリー |
| commit-msg | コミットメッセージ、著者・コミッター、参照名 |
| pre-push | 検査済み基準点でカバーされていない履歴と削除済みファイル、著者・メッセージ、タグ、push対象SHAと送信先参照名 |

pre-pushは通常の履歴と送信対象を一緒にたどり、検査対象の各コミットの著者・メッセージを確認します。ファイルは最初のコミットのツリーと、以後のコミットで最初の親から追加・変更されたものをGitからまとめて読み取ります。変更のないファイルは親側の検査で確認し、マージのもう一方の親も履歴としてたどります。後のコミットで削除されたファイル、移動先や種別が変わったファイル、送信するタグ・参照名も確認します。

同じパス・ファイル種別・Gitオブジェクトの組み合わせは、1回の検査で1度だけ確認します。これにより、コミットごとに全ファイルを列挙していた処理を省けます。手動の `--all-history` は基準点の有無にかかわらず全履歴を検査します。pre-pushの検査は10分、コミット時の検査は5分を上限とし、検査の失敗や時間超過で操作を停止します。

通常の履歴検査は`HEAD`と`refs/heads/`、`refs/remotes/`、`refs/tags/`を起点にします。ツールのローカル実行用名前空間は通常範囲に含めませんが、`--revisions`やpre-pushで明示した参照・SHAは祖先も検査します。

手動実行では次のコマンドを使います。

```sh
python3 -I -B scripts/check_public_data.py --staged --worktree
python3 -I -B scripts/check_public_data.py --all-history
python3 -I -B scripts/check_public_data.py --worktree-strict
python3 -I -B -m unittest discover -s tests/repository -t . -p test_public_data_guard.py -v
```

ローカル検査は、未承認のGUID・クラウドID・ホスト名・メール・IP・端末の絶対パス、代表的な秘密値、認証付きURLを対象にします。UTF-16、URL・Unicodeエスケープ、代表的なBase64も上限付きで検査します。未承認のバイナリー・埋め込み素材・過大なファイル・シンボリックリンクは要確認として停止します。履歴不足・読み取り失敗・不正なポリシー・検査起動失敗も成功扱いにしません。

検出値や本文はログへ出さず、規則名・実行内の連番・行番号だけを表示します。調査時も実値をIssueやCIログへ貼らず、保護したローカル領域で確認します。

## 検査済み基準点

メンテナーは本家の `main` を検査し、合格したコミットと公開検査規則の版を注釈付きGitタグに記録します。タグ名は `public-data-checkpoint-<FULL_COMMIT_SHA>-<RULES_SHA256>` です。タグには本家リポジトリ、`refs/heads/main`、規則のSHA-256を記録し、検査したコミットを指します。規則の版には公開情報スキャナーと許可リストを含めます。

手元に現在の規則の版で発行された基準点タグの候補がある場合、pre-pushは固定された本家リポジトリにHTTPSで1回照会します。手元のタグのオブジェクトIDが本家に公開された同名タグと一致した場合に、そのコミットと祖先の再検査を省きます。未検査のコミットは別ブランチから取り込んだ履歴も含めて検査し、タグと参照名、送信先参照、送信する先端ツリーも確認します。本家への照会に失敗した場合や、現在の規則で使えるタグがない場合は全履歴を検査します。`EGAKUMI_PRIVATE_TERMS_FILE` に企業固有語を指定した場合は、その規則で全履歴を検査します。

### コントリビューターによるタグの取得

コントリビューター側の設定は、上記のフックの有効化だけです。forkからcloneした場合や新しい基準点が手元にない場合は、次のコマンドで本家が公開したタグを取得できます。通常のブランチのpushでは検査用タグを指定する必要はありません。

```sh
git fetch https://github.com/hrkd83/egakumi 'refs/tags/public-data-checkpoint-*:refs/tags/public-data-checkpoint-*'
```

### 本家リポジトリでの初回設定

管理者は、基準点を使う変更を `main` に取り込む前に、本家の `Settings` → `Rulesets` → `New tag ruleset` で、`public-data-checkpoint-*` に一致するタグを対象とした次の2つのルールセットを作り、両方を `Active` にします。 [GitHubのルールセット作成手順](https://github.com/github/docs/blob/main/content/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/creating-rulesets-for-a-repository.md#creating-a-branch-or-tag-ruleset)

| 用途 | 有効にするルール | Bypass list |
| --- | --- | --- |
| 検査済み基準点の発行 | `Restrict creations` | 基準点を発行する指定のメンテナーに該当するチーム、ロール、またはGitHub Appだけを登録 |
| 発行済みタグの保護 | `Restrict updates` と `Restrict deletions` | 空欄 |

メンテナーに付与するバイパスは、発行用ルールセットに限定します。適用後、初回の運用開始前に基準点用のタグ一覧を確認します。次のコマンドが終了コード0で出力なしなら、対象タグは0件です。既存タグがある場合は、すべてのタグで発行経緯と対応する検査結果を確認できた時点で運用を開始します。 [タグで利用できるルール](https://github.com/github/docs/blob/main/content/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets.md#restrict-creations)

```sh
git ls-remote --refs --tags https://github.com/hrkd83/egakumi 'refs/tags/public-data-checkpoint-*'
```

### メンテナーによる発行

ルールセットの適用を確認したうえで、変更の内容確認とGitHubの必須チェックを終えて本家の `main` にマージした後、ローカルの `main` を更新して次を実行します。まとめてマージした場合は、まとめた時点の `main` で実行できます。タグの作成には公開用のGit著者情報を使います。

```powershell
git switch main
git pull --ff-only https://github.com/hrkd83/egakumi main
python3 -I -B scripts/check_public_data.py --issue-checkpoint
```

発行コマンドは本家の `main` と一致することを確認し、履歴検査に合格したコミットへローカルでタグを作成します。初回、検査規則を変更した後、企業固有語の辞書を指定した場合は、対象コミットまでの全履歴を検査します。検査規則が変わらず、取得済みの基準点が有効であれば、新たに取り込んだ履歴を検査します。企業固有語の辞書や検査ログはタグに含めません。コマンドが成功したら、表示されたタグ名を指定して、本家リポジトリのGitタグとして公開します。

```powershell
$tag = '<TAG_PRINTED_BY_ISSUER>'
git push https://github.com/hrkd83/egakumi "refs/tags/$tag"
```

GitHub Actionsは従来の `Secret check` を実行します。公開情報の履歴検査はメンテナーの端末で行い、タグの発行・公開は明示的に実行します。

## ローカル保存先と確認範囲

実環境の入力・秘密・状態・生成入力・証跡は、`.local/<environment>/`の`params.local.json`、`secrets/`、`state/`、`generated/`、`evidence/`へまとめます。`.azure/`はazdのローカル環境に使います。私有ディレクトリは権限700、秘密を含むファイルは600で保護します。正式手順で選んだ環境と明示した入力だけを使い、別の配置先や過去の状態を自動探索・流用しません。

チェックアウト直下の`.local/`と`.azure/`は、通常・strictのどちらでも内容を読みません。ルート自体がシンボリックリンクなら拒否します。ステージ・追跡ファイル・検査対象履歴へ入った場合は、空ファイルや合成データでもパス自体を拒否します。下位ディレクトリの同名領域や、その他のignore対象へ例外を広げません。

通常の作業ツリー検査では`.git`、依存・ビルド用の`.venv`、`apps/portal/node_modules`、`apps/portal/.next`と、ローカル教材用の`docs/study`を除外します。これらの除外は企業情報の保存許可でも、ステージ・履歴検査の除外でもありません。`docs/study`はローカル専用で、現在の追跡対象や送信する先端ツリーへ含めません。strictでは教材・依存生成先も確認し、私有2領域の内容は引き続き除外します。

`.state/`、ルートの`secrets/`、`params/*.local.json`、`infra/main.parameters.json`、アプリ直下の`.env*`等は実情報の保存先ではありません。利用者が明示したチェックアウト外の保護入力や、ツールがホーム等で管理する認証キャッシュは別に扱い、勝手にコピー・変更・削除しません。

Pythonのbytecodeには端末の絶対パスが入ることがあります。正式CLIは保存を抑止し、子のPythonにも継承します。開発用の`python -m`・`python -c`は`-B`または`PYTHONDONTWRITEBYTECODE=1`を指定します。bytecodeのignoreは保存境界を緩めません。

## ローカル許可リストと差分レビュー

正本は[scripts/public-data-policy.json](../scripts/public-data-policy.json)です。公開仕様の共通定数と、独立した合成例・テスト値を区別します。例外には規則・値・完全一致のファイルパス・理由を記録し、公開定数の根拠や配布素材の権利を同じPRでレビューします。企業・実環境の値を例外へ追加して通過させません。

独立した合成試験や共通定数を含む資材を撤去しても、そのコミットが検査対象の履歴に残る間は、確認済みの値と過去の完全一致パスの許可定義を保持します。これは履歴の読取りに必要な定義であり、撤去したコードや運用経路を復活させるものではありません。実環境の値を履歴用の例外に追加することはできません。

画像・音声等は、表示内容・メタデータ・埋め込みを人が確認し、公開素材のパスとSHA-256を記録します。変更後は再確認します。実情報や機密ファイルのハッシュを公開許可に使いません。CI用の承認記録や、許可リスト更新のための先行PRは不要です。

公開前には、差分・新規ファイル全文・ファイル名・コミット情報・素材の内容を確認します。任意の企業情報や、画像・音声の意味をスキャナーだけで判定できるとは扱いません。追加の企業固有語をローカルで検査する場合は、チェックアウト外の保護ファイルを`EGAKUMI_PRIVATE_TERMS_FILE`で指定できます。この辞書はGitHubへ送信しません。

## GitHub Actionsの軽量な秘密検査

[検査workflow](../.github/workflows/secret-check.yml)は、[scripts/check_secrets.py](../scripts/check_secrets.py)で比較元・比較先のcommit間に変更された追跡ファイルを検査します。Python標準ライブラリーだけで実行します。

```sh
python3 -I -B scripts/check_secrets.py --base HEAD^ --head HEAD
```

CIの対象は秘密鍵ブロックと、形式を識別できる既知のAPIトークン・アクセストークンです。検出値はログへ出しません。企業ID・Azure／EntraのID・ドメイン・IP・著者情報・過去履歴はCIの判定対象に含めず、ローカル検査と差分レビューで確認します。Base64の再帰展開や、バイナリー素材・許可リストの承認処理もCIでは行いません。

2MiBを超えるファイルと、NULを含むバイナリーは読み取り検査を省略し、件数だけを表示します。これらの内容は差分レビューで確認します。

mainの必須チェック名は`Secret check`です。PRレビューとブランチ保護を維持し、このチェックの成功を確認して取り込みます。移行用の手動実行や追加の承認設定は不要です。

CIはGitHubへ送信した後に動くため、送信前の確認はローカルのフックと差分レビューで行います。CIの成功は、実環境情報が一切含まれないことの証明にはしません。
