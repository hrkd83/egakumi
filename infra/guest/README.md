# Azure内で実行するスクリプト

| ファイル | 役割 | 実行元 |
| --- | --- | --- |
| [certificate.ps1](certificate.ps1) | 公開TLS証明書の発行・更新、専用Vaultへの保存と復旧 | 証明書用Container Apps Job |
| [configure-management-windows.ps1](configure-management-windows.ps1) | Windows管理VMのホスト時刻同期、ログオン監査、初期ローカル管理者の無効化 | [管理VMの初期化](../modules/management/management-audit.bicep) |

証明書ワーカーは [証明書Jobのイメージ構築処理](../../scripts/deployment/helpers/certificate_image.py) が組み込みます。管理VM用スクリプトはBicepに埋め込まれ、Managed Run Commandで実行されます。操作と認可は [管理VMの保守手順](../../docs/operations/management-client.md#管理vmから保守データを取得する) を参照してください。
