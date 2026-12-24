# Entraアプリのフェデレーション資格情報

PortalとCredential Brokerは利用者の認可コード交換で、それぞれのユーザー割り当てマネージド ID（UAMI）を使います。Credential BrokerはGraphへのOn-Behalf-Of（OBO）交換にも専用UAMIを使います。購読キー経由のGraph接続では、APIM Credential Managerが物理プロバイダーごとのフェデレーション資格情報で交換します。Entraアプリ登録はすべて保護paramsの `tenantId` が示すテナントに属します。

## 構成を照合する

| 用途 | 基盤の保護記録 `state/latest.json` | Entra登録を確認する章 |
| --- | --- | --- |
| Portalの認可コード交換 | `outputs.portal.authIdentity` | [Portalアプリの登録](../setup/11-entra-portal.md) |
| Credential Brokerの認可コード交換 | `outputs.gatewayFoundation.credentialOidcIdentity` | [Credentialアプリの登録](../setup/10-entra-credential.md) |
| Credential BrokerのGraph OBO交換 | `outputs.gatewayFoundation.graphOboIdentity` | [APIアプリの登録](../setup/09-entra-api.md) |
| GraphのCM接続 | APIMが生成した物理プロバイダーごとのフェデレーション情報 | [Graph用アプリのフェデレーション資格情報](../setup/12-entra-graph.md#12-4-entra担当がフェデレーション資格情報を登録する) |

1. 同じ環境のparams、基盤の配備記録、Container AppのID割当を確認します。保護記録のUAMIのResource ID、Client ID、Principal IDをAzureポータルの値と照合します。
2. UAMIを使うEntraアプリの「証明書とシークレット」→「フェデレーション資格情報」で、発行者 `https://login.microsoftonline.com/<TENANT_ID>/v2.0`、サブジェクトのUAMI Principal ID、オーディエンス `api://AzureADTokenExchange` を確認します。
3. Entraのトークン交換で失敗する場合は、テナント・アプリClient ID・UAMIの割当とClient ID・フェデレーション資格情報の3値を照合します。委任アクセスが拒否される場合は、対象アプリの権限と管理者同意を確認します。保存する診断記録にはエラー種別と操作時刻だけを必要に応じて含め、アクセストークン、client assertion、認可コードを記録しません。

GraphのCM接続は、[フェデレーション資格情報の照合](../setup/12-entra-graph.md#12-5-照合担当がentraとapimの設定を確認する)で各物理プロバイダーを読み、APIMが返したissuer、subject、audienceをアプリの資格情報と突き合わせます。プロバイダーを再作成した場合も、APIMから3値を読み戻して確認します。

## 計画的にIDを交換する場合

同じ名前でUAMIを作り直すとPrincipal IDとClient IDが変わります。IDの交換は、対象環境の基盤とその配備記録を更新し、対応するアプリに新しいPrincipal IDのフェデレーション資格情報を登録してから行います。PortalとBrokerには各用途のUAMIを割り当てます。同じEntraアプリで切り替える場合は、受入が終わるまで旧UAMIとその資格情報を保持できる構成かを確認します。

変更後は [配備後の確認](../setup/17-verify-deployment.md) に沿って、Portalへの新規ログイン、Gateway APIの試用、Graph `/me` の本人照合を実施します。復旧の要否を確認できた時点で、不要になったフェデレーション資格情報と旧UAMIの割当を回収します。対象アプリと使用中のPrincipal IDを照合してから個別に操作します。

## 侵害が疑われる場合

1. 対象のContainer Appを隔離し、対応するEntraアプリから該当するフェデレーション資格情報を削除します。専用UAMIを実行環境から外し、ほかのリソースへの割当と、割当・アプリ資格情報を変更できる権限を調べます。 [マネージドIDの保護](https://learn.microsoft.com/en-us/entra/identity/managed-identities-azure-resources/managed-identity-best-practice-recommendations)
2. 既に発行されたトークンとアプリ内セッションを確認します。Container App側にもアクセスされた場合は、対象に応じてPortalのセッションと保存済みAPI認可、またはBrokerの接続セッションを失効させます。読み取られた可能性のあるセッション署名鍵、保存用暗号鍵、Broker共有鍵を確認し、対象の値を更新します。Graph用のプロバイダーが対象の場合は、該当するフェデレーション資格情報と接続を特定し、無効化後に新規接続とGraphへの呼び出しを確認します。 [Brokerの運用](credential-broker.md)
3. 旧経路での新規トークン交換が拒否されることを確認します。管理者が確認した新しい専用UAMIと資格情報で復旧し、対象機能を再試験します。
