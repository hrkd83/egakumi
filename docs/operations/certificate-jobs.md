# 公開TLS証明書のJob

公開TLSの初回発行と定期更新を専用の内部Azure Container Apps環境で行います。実行用IDとイメージの取得用IDを分けます。公開TLSのACMEアカウントと証明書は公開TLS用Key Vaultへ、実行結果と排他情報は専用Blobコンテナーへ保存します。

## 空環境から構築する

1. [公開DNS](../setup/02-public-dns.md)で公開ゾーンとACME検証専用ゾーンのNS委任、Gateway・Portalのチャレンジ用CNAMEを準備します。[DNS用IDの設定](../setup/03-dns-identity.md)で検証専用ゾーンのTXTの読取・書込・削除を許可します。
2. 初回は`azd up`を実行します。`azd provision`でも同じ基盤の構築工程を実行できます。基盤では管理VM、非公開ACRとPrivate Endpoint、Key Vault、証明書用の専用ACA環境、状態保存用Storageを作ります。初回構築前に、VNet内で証明書専用ACA用の `CertificateJobSubnet`（/27）を確保します。
3. 初回作成や検証済みソースの変更時は、専用の `BuildWorkerSubnet` に操作中だけLinux VMを作成します。VMは公開IPと利用者のSSH鍵を持たず、配備処理がRun Commandでビルドを実行します。試行専用のユーザー割り当てマネージドIDに`certificate-jobs`だけの`Container Registry Repository Writer`を一時付与し、Private Endpoint経由で非公開ACRに登録します。イメージのdigestを確定してから一時権限、VM、専用IDを回収します。ビルド中はACRの公開アクセス、信頼サービスの例外、管理者アカウントを無効にします。
4. `postprovision` が固定digestのJobを開始します。公開TLS Jobは検証専用ゾーンのリソースIDとCNAME宛先からTXTを指定し、DNS-01で必要な検証値を追加して検証後に回収します。対象の実行が成功し、両公開ホストをカバーする証明書の登録を確認してからAppGWとWAFを配備します。AppGWの配備結果を確認した後、構築実行者の権限で公開ゾーンのAエイリアスを設定します。

Posh-ACMEの専用TXTアダプターは、ARMで対象のレコードセットを読み取り、ETagを使って条件付きで変更します。並行変更と競合した場合は対象を読み直し、今回の検証値だけの追加・回収を再試行します。

Jobの実行IDは公開TLS用の専用コンテナーへ書き込みます。初回発行や手動実行の結果確認は専用の一時Linux VMで行います。試行専用IDの読み取り権限は今回の結果Blobに限定し、一覧取得を禁止する条件とUTCの有効期限をストレージ側に設定します。処理後は権限、VM、専用IDを回収します。

Azure受入では、ビルドVMと証明書用ACAの双方でACRのログイン名とリージョン別データ名がPrivate Endpointへ解決することを確認します。ビルドVMのpush、証明書用ACAの固定digestのpull、結果取得用VMのPrivate Endpoint経由のBlob読み取りをそれぞれ確認します。ACRは`AbacRepositoryPermissions`とACAが要求するARMオーディエンスのトークンを使います。証明書用の取得IDには`certificate-jobs`と`firewall-ca`だけの`Container Registry Repository Reader`を付与します。 [ACRのPrivate Link](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-private-endpoints) [ACRのリポジトリ権限](https://learn.microsoft.com/en-us/azure/container-registry/container-registry-rbac-abac-repository-permissions)

## 再開と更新

- 初回発行やイメージ登録が中断した場合は、同じ環境の保護stateを保持して再実行します。開始応答が不明な場合は既存の実行を照合します。同じ環境を別端末から同時に構築・更新しません。ACMEの新規注文が受理されたか不明で、注文の識別子がまだ永続化されていない場合は、注文を重ねず調査のために停止します。
- 一時VMは起動後に停止タイマーを検証してから権限を取得します。構築端末が強制終了するとACRのWriter割当自体は残る場合があります。VMは設定した時刻に自動停止し、次回の同じ操作で保護stateの対象を回収します。構築や撤去でもAzureの所有タグと権限を照合して残存リソースを回収します。
- 公開TLSの定期更新はACAのスケジュールで起動します。手動確認・更新・同期の入口は [公開TLS証明書の運用](secrets-and-certificates.md#tls証明書を更新し公開httpsまで確認する) です。既定では12時間ごとに確認し、有効期限30日前から更新を試みます。計画更新と定期実行はBlobリースで調整します。
- 更新にも同じチャレンジ用CNAMEと検証専用ゾーンを使います。失敗した場合は、検証用TXTを操作できるUAMIか、公開CNAMEが保護paramsと同じ名前を指しているか確認します。
- ACME認証が再利用された実行では、新しい検証TXTが作成されない場合があります。失敗後にTXTが残った場合は、DNS担当者が該当する証明書注文と検証値を照合します。
- AppGWのKey Vault参照はバージョンなしです。Key Vaultの新しい版と実際に両ホストが配信する版を別々に確認します。Jobの失敗、長時間未実行、証明書の期限を監視します。 [AppGWの証明書更新](https://learn.microsoft.com/en-us/troubleshoot/azure/application-gateway/troubleshoot-application-gateway-key-vault-certificate)
- Jobの開始・変更権限は証明書運用担当に限定します。 [ACA Jobの開始権限](https://learn.microsoft.com/en-us/azure/container-apps/jobs#permissions)

<a id="acme-dns-troubleshooting"></a>

### ACME検証用のCNAMEが一致しない場合

[第02章](../setup/02-public-dns.md)でAzureの登録内容と再帰DNSの応答が一致しない場合や、証明書の発行・更新でDNS検証に失敗した場合に使います。通常の構築では権威DNSへの直接照会は不要です。

1. 公開ゾーンと検証専用ゾーンの委任先、対象のCNAMEの名前と宛先を確認します。変更直後は、再帰DNSが変更前の値をキャッシュしている場合があります。
2. 不一致が続く場合は、直接照会が許可された端末から公開ゾーンの権威DNSに問い合わせると、キャッシュを介さずに公開中の値を確認できます。次の架空の例では、`<割当NS>` をAzureの公開ゾーンの **概要** に表示されたネームサーバーの1つに置き換え、対象の公開名を指定します。

   ```sh
   dig @<割当NS> +norecurse +noall +comments +answer CNAME _acme-challenge.gateway.example.com
   ```

3. 応答の `status` が `NOERROR` で `aa`（権威応答）がある場合は、`ANSWER SECTION` の宛先を照合します。予定の値なら再帰DNSのキャッシュや委任経路を、異なる場合は編集したゾーンとレコードを確認します。タイムアウトだけではレコードの正否を判断できません。必要に応じてDNS担当者に照合を依頼します。
4. [第02章の確認](../setup/02-public-dns.md#3-公開ゾーンに検証用cnameを登録する)に戻り、再帰DNSで両ゾーンのNSとCNAME 2件が一致することを確認します。
