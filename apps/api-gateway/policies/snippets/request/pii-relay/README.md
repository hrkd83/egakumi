# 専用PII中継への転送

[control.xml](control.xml) と [control.cs](control.cs) は、REST と Responses WebSocket の接続時に共通で使います。
認証・操作認可後に `X-PII-Masking` を確認し、外部から送られた内部用ヘッダーを削除します。
対象操作では指定なし・`true` でマスキング有効、`false` で無効です。不正値・複数指定・対象外操作での指定は 400 で拒否します。

[backend.xml](backend.xml) は REST の送信先を操作単位で選択します。
`piiMasking` のある操作はマスキングの要否にかかわらず `core-pii-relay` へ送り、判定を `X-Core-Pii-Mask` に設定します。
Responses の画像枚数の調整も専用中継で行います。それ以外の操作は API 既定の送信先と認証を使います。
