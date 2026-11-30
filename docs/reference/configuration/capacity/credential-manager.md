# Credential Manager・Entra・外部APIの容量

[3環境の初期配備値](../environment-capacity.md)

Graphの委任接続には全プロファイル共通で12プール、各8,000件の登録枠を用意する。Gateway配備で同じAPIM内にproviderを作成し、BrokerのSQL台帳にプールの上限を登録する。各利用者の接続は本人が初回に使うときに作成する。 [サービス別JSON](../../../../infra/config/capacity/credential-manager.json) · [接続プールの設計](../../identity/credential-pool-design.md)

APIMの公開料金表には、Credential Managerのprovider数や接続登録枠に応じた個別の課金項目は掲載されていない。プールを増やすと、毎時のBroker照合Jobが確認するproviderが増え、Jobの実行時間に応じた従量費が増える場合がある。 [APIMの料金](https://azure.microsoft.com/en-us/pricing/details/api-management/) · [Container Apps Jobの課金](https://learn.microsoft.com/en-us/azure/container-apps/billing#jobs)

| サービス | 容量を測る単位と受入 |
| --- | --- |
| Entra・マネージドID | 初回サインイン、OBO交換、同時起動・資格情報更新を別に集計し、テナント・アプリごとの429・遅延を測る。Azureと利用者Entraが異なる構成でも試験する。 |
| Microsoft Graph・APIM Credential Manager | Graphはアプリ・テナント・APIのスロットリングを確認する。個人CMではAPIMの本人照合とGraphの業務呼び出しを両方数える。CMの認可呼び出し枠は1接続あたり最大250回/分で、実際の処理量はAPIM・Broker SQLの容量や接続先の制限に依存する。 [Graphの枠](https://learn.microsoft.com/en-us/graph/throttling-limits) · [Credential Managerの枠](https://learn.microsoft.com/en-us/azure/api-management/credentials-overview#limits) |
| 追加REST・MCPの提供先 | 提供先が公布したRPS、同時接続、処理・ストリーム時間、429の扱いを個別に登録する。異なる提供先での余剰を相互に使える前提を置かない。 |

ACMEの発行・再試行は共有ドメインの注文枠を消費する。環境並行構築ではARM・DNS更新・RBAC付与・登録のスロットリングと再開を試験する。 [公開DNSと発行手順](../../../setup/05-public-dns.md) · [ARMのスロットリング](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/request-limits-and-throttling)
