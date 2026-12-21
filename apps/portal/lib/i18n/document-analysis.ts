import type { Locale } from "./config.ts";

/** 文書解析のモデル選択、ファイル入力と結果表示に使う日本語文言です。 */
const ja = {
  pendingKey: "この解析結果を確認するには、同じタブで同じ購読キーを使ってください。認証方式やキーを変更すると、この画面からは確認を再開できません。",
  title: "Document Analysis", intro: "PDFや画像の文字を読み取り、Layoutモデルでは段落・表・文書の構造も抽出します。ファイルを選んで実際の解析結果を確認できます。",
  model: "解析モデル", read: "Read — 文字の読み取り（OCR）", layout: "Layout — 文字・表・文書構造",
  readHelp: "印刷文字・手書き文字とページ上の配置を読み取ります。", layoutHelp: "OCRに加えて、段落・表など文書の構造を取得します。検出内容は文書により異なります。",
  file: "解析するファイル", chooseFile: "ファイルを選択", fileHelp: "PDF / JPEG / PNG / TIFF / BMP / HEIF / DOCX / XLSX / PPTX / HTML · 提供元と通信経路の上限まで。URL指定はできません。全ページを解析し、ページの省略は行いません。",
  limits: "ファイルはAzure Document Intelligenceの上限500 MBと通信経路の技術上限に従います。利用するAzureの料金プランによって受理可能な容量・ページ数は異なります。",
  async: "POSTで解析を開始し、202応答で返る参照を使って同じGatewayへ状態を確認します。Portalは自動で完了まで確認します。提供元の結果保持期間は24時間です。",
  privacy: "選択したファイルは解析のためにAzureへ送信します。Portalではファイルを保存しません。結果は画面表示中のメモリーで保持します。",
  execute: "文書を解析", resume: "解析結果の確認を再開", running: "文書を解析しています…", waiting: "解析の完了を待っています。ページ数や文書の内容により時間がかかります。", noResult: "ファイルを選んで解析すると結果が表示されます。",
  cancelled: "画面からの待機を停止しました。「解析結果の確認を再開」で、文書を再送せず結果を確認できます。開始済みの解析は継続します。", emptyText: "文字は検出されませんでした。", pages: "解析ページ", pageNumbers: "ページ番号", tables: "検出した表", text: "抽出した全文", table: "表", row: "行", column: "列", cell: "内容", noTables: "表は検出されませんでした。", cells: "表のセル", copied: "コピーしました", invalidFile: "対応形式とファイルサイズを確認してください。", raw: "解析結果のJSON", docs: "Microsoft公式のAPI仕様", timeoutNote: "タイムアウトした場合、完了済みか確認できないため自動再試行は行いません。",
  errors: {
    ApiAuthenticationRequired: "Portalと同じMicrosoftアカウントでAPI試用に接続してください。", ApiAuthenticationBusy: "API認証を更新しています。",
    ApiAuthenticationUnavailable: "API認証を確認できませんでした。",
    AuthenticationRequired: "Portalへのサインインが必要です。", AuthenticationUnavailable: "本人確認に失敗しました。時間をおいて再実行してください。", RequestNotAllowed: "この操作は許可されていません。", InvalidRequest: "入力を確認してください。", DocumentTooLarge: "提供元または通信経路が受け付けるファイル容量を超えています。", UnsupportedDocument: "PDF / JPEG / PNG / TIFF / BMP / HEIF / DOCX / XLSX / PPTX / HTMLのファイルを指定してください。形式とファイル内容が一致している必要があります。", DocumentRejected: "解析サービスが文書を受け付けませんでした。破損や暗号化がないか、対応した文書かを確認してください。", GatewayNotConfigured: "Gatewayの接続先が設定されていません。", GatewayUnauthorized: "Gatewayでこの呼び出しが許可されませんでした。", RateLimitExceeded: "呼び出し上限に達しました。時間をおいて再実行してください。", DocumentAnalysisTimeout: "解析の待機時間を超えました。文書を確認し、必要な場合に再実行してください。", DocumentAnalysisUnavailable: "解析サービスに接続できませんでした。時間をおいて再実行してください。", DocumentAnalysisFailed: "文書を解析できませんでした。対応形式やファイル内容を確認してください。", DocumentResultTooLarge: "解析結果が通信経路または実行環境の技術上限を超えました。", RequestCancelled: "解析の待機を停止しました。", DocumentOperationExpired: "解析結果の保持期間が終了しました。", DocumentOperationUnavailable: "この解析結果を取得できません。本人と保持期間を確認してください。",
  },
};
export type DocumentAnalysisDictionary = typeof ja;
const en: DocumentAnalysisDictionary = {
  pendingKey: "Keep this tab open and use the same subscription key to check the result. Changing the key or sign-in method clears the reference to this analysis.",
  title: "Document Analysis", intro: "Read text from PDF files and images. The Layout model also extracts paragraphs, tables, and document structure. Choose a file to inspect a real analysis result.",
  model: "Analysis model", read: "Read — OCR text extraction", layout: "Layout — Text, tables, and structure", readHelp: "Extracts printed and handwritten text with its page placement.", layoutHelp: "Adds paragraphs and tables to OCR. Detected structures depend on the document.",
  file: "Document to analyze", chooseFile: "Choose a file", fileHelp: "PDF / JPEG / PNG / TIFF / BMP / HEIF / DOCX / XLSX / PPTX / HTML · Up to provider and transport limits. URLs are not accepted. All pages are analyzed without truncation.", limits: "Files follow the Azure Document Intelligence 500 MB maximum and transport limits. Accepted capacity and page counts also depend on your Azure pricing tier.",
  async: "POST starts analysis and returns HTTP 202. Poll the same Gateway using the returned operation reference. The Portal waits automatically; the provider retains results for 24 hours.", privacy: "The selected file is sent to Azure for analysis. The Portal does not save the file. Results remain in memory while this page is open.",
  execute: "Analyze document", resume: "Resume checking analysis", running: "Analyzing document…", waiting: "Waiting for analysis. Processing time depends on the number of pages and document content.", noResult: "Choose a file and an access token, then run analysis to view the result.", cancelled: "Stopped waiting in this page. Resume checking to retrieve the result without resubmitting the document. Analysis already started continues.", emptyText: "No text was detected.", pages: "Analyzed pages", pageNumbers: "Page numbers", tables: "Detected tables", text: "Full extracted text", table: "Table", row: "Row", column: "Column", cell: "Content", noTables: "No tables were detected.", cells: "Table cells", copied: "Copied", invalidFile: "Check the file format and size.", raw: "Analysis result JSON", docs: "Microsoft API documentation", timeoutNote: "A timeout does not confirm whether analysis completed, so requests are not retried automatically.",
  errors: {
    ApiAuthenticationRequired: "Connect to try the API using the Microsoft account you used for the Portal.", ApiAuthenticationBusy: "API authentication is refreshing.",
    ApiAuthenticationUnavailable: "API authentication could not be checked.",
    AuthenticationRequired: "Sign in to the Portal.", AuthenticationUnavailable: "Your identity could not be checked. Try again later.", RequestNotAllowed: "This operation is not allowed.", InvalidRequest: "Check the input.", DocumentTooLarge: "The file exceeds a provider or transport limit.", UnsupportedDocument: "Choose a PDF, JPEG, PNG, TIFF, BMP, HEIF, DOCX, XLSX, PPTX, or HTML file. The file contents must match its format.", DocumentRejected: "The analysis service rejected this document. Check for damage, encryption, or an unsupported document.", GatewayNotConfigured: "The Gateway origin is not configured.", GatewayUnauthorized: "The Gateway denied this request.", RateLimitExceeded: "The request limit was reached. Try again later.", DocumentAnalysisTimeout: "Analysis timed out. Check your document and retry if needed.", DocumentAnalysisUnavailable: "The analysis service could not be reached. Try again later.", DocumentAnalysisFailed: "The document could not be analyzed. Check its format and contents.", DocumentResultTooLarge: "The analysis result exceeds a transport or runtime technical limit.", RequestCancelled: "Stopped waiting for analysis.", DocumentOperationExpired: "The analysis result retention period has ended.", DocumentOperationUnavailable: "This analysis result is unavailable. Check the signed-in user and retention period.",
  },
};

/** 検証済みロケールに応じて同じ文書解析項目を返します。 */
export function getDocumentAnalysisDictionary(locale: Locale): DocumentAnalysisDictionary { return locale === "en" ? en : ja; }
