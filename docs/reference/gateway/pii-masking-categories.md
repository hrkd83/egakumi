# Azure Language Text PII の検出タグと APIM のマスキング

`X-PII-Masking` が `true` または未指定のとき、Broker はモデル入力の検出範囲を判定し、APIM が今回の入力にマスクを適用します。表の `●` はマスクするカテゴリ、空欄は保持するカテゴリです。組み込み Web 検索の最終クエリは追加検査の対象外です。 [PII マスキングの受付契約](apim-policy-catalog.md#生成aiの入力に対するpiiマスキング)

## 推論時の検出条件

Azure Language Text PII の API 版とモデル版には `2026-05-01` を指定します。Language の既定の検出条件を使い、Broker が応答の `category` と `type` を照合して、保持する範囲を判定します。独立した `POST /tools/pii/v1/redact` とその生成 MCP は専用の設定を使います。 [PII タスクのパラメーター](https://learn.microsoft.com/en-us/rest/api/language/analyze-text/analyze-text/analyze-text?view=rest-language-analyze-text-2026-05-01#piitaskparameters)

- 表の195カテゴリのうち、空欄の17カテゴリを保持します。これには `Date`、`DateOfBirth`、`ExpirationDate`、`IPAddress` が含まれます。
- 表にない `category` のうち、`PersonType`、`Quantity`、`DateTime` は `type` にかかわらず保持します。たとえば `category` が `DateTime` で `type` が `DateAndTime` の場合も該当します。
- `category` が `Numeric` の場合は、`type` が `Age`、`Quantity`、`Number` のときだけ保持します。`type` が欠けた `Numeric`、個人の識別番号やカード番号などの専用カテゴリ、未知のカテゴリはマスクします。

**個人情報の扱い**　マスキングを有効にしても、保持対象と判定された人名、生年月日、年齢、IP アドレスなどはそのままモデルに渡ります。ほかのマスク対象と重なる部分は `*` に置き換えます。

公式 REST の `PiiCategory`（API `2026-05-01`）に載る195の個別カテゴリを掲載しています。`†` を付けた18カテゴリは、旧 API `2025-11-01` の列挙には含まれていません。`（プレビュー）` は公式ガイドの表記です。実際に検出されるタグは入力の言語や検出モデルに応じます。 [2025-11-01 のカテゴリ定義](https://learn.microsoft.com/en-us/rest/api/language/analyze-text/analyze-text/analyze-text?view=rest-language-analyze-text-2025-11-01#piicategory) · [2026-05-01 のカテゴリ定義](https://learn.microsoft.com/en-us/rest/api/language/analyze-text/analyze-text/analyze-text?view=rest-language-analyze-text-2026-05-01#piicategory) · [公式の Text PII カテゴリガイド](https://learn.microsoft.com/en-us/azure/ai-services/language-service/personally-identifiable-information/concepts/entity-categories#supported-pii-entity-list)

タグ名は REST 定義の値で統一しています。ガイドで `VIN` と記載される車両識別番号は、表では `VehicleIdentificationNumber` です。`All` と `Default` は `piiCategories` の選択値です。 [REST のカテゴリ定義](https://learn.microsoft.com/en-us/rest/api/language/analyze-text/analyze-text/analyze-text?view=rest-language-analyze-text-2026-05-01#piicategory) · [カテゴリの指定方法](https://learn.microsoft.com/en-us/azure/ai-services/language-service/personally-identifiable-information/how-to/redact-text-pii#select-which-entities-to-be-returned)

## 共通・資格情報

| 検出タグ | 検出する情報 | マスキング | 用途・理由 |
| --- | --- | :---: | --- |
| `Airport` | 空港名（プレビュー） † | | 発着地や乗り継ぎ先を特定し、移動経路や関連資料を確認するため。 |
| `City` | 都市・市区町村名（プレビュー） † | | 記事や資料が扱う都市・自治体の特定や地域別の検索に使うため。 |
| `GPE` | 国・地域などの地政学的な名称（プレビュー） † | | 国・地域を手掛かりに、関連資料や出来事を照合するため。 |
| `Location` | 場所・地名（プレビュー） † | | 地名を手掛かりに、記事中の場所や関連資料を確認するため。 |
| `State` | 州・都道府県などの行政区画名（プレビュー） † | | 州・都道府県ごとの制度や地域情報を検索・比較するため。 |
| `Address` | 住所 | ● | |
| `Age` | 年齢 | | 公開プロフィールや統計など、年齢が意味を持つ記述を解釈するため。 |
| `DateOfBirth` | 生年月日（プレビュー） | | 日付を生年月日として誤検出した場合も、日付の計算や比較に使えるようにするため。 |
| `DriversLicenseNumber` | 運転免許証番号（プレビュー） | ● | |
| `Email` | メールアドレス | ● | |
| `IPAddress` | IP アドレス | | ネットワーク構成や障害を調べる際に、接続先や通信経路を照合するため。 |
| `LicensePlate` | 車両のナンバープレート番号（プレビュー） † | ● | |
| `PassportNumber` | 旅券番号（プレビュー） | ● | |
| `Password` | パスワード（プレビュー） † | ● | |
| `Person` | 人名 | | 著者・登場人物を特定し、著書や記事の検索・出典確認に使うため。 |
| `PhoneNumber` | 電話番号 | ● | |
| `URL` | URL | | 元の記事や資料を開き、引用や要約の出典を確認するため。 |
| `VehicleIdentificationNumber` | 車両識別番号（VIN）（プレビュー） | ● | |
| `ABARoutingNumber` | 米国の金融機関を識別する ABA ルーティング番号 | | 米国の金融機関をルーティング番号から照会するため。 |
| `BankAccountNumber` | 銀行口座番号（プレビュー） | ● | |
| `CreditCardNumber` | クレジットカード番号 | ● | |
| `InternationalBankingAccountNumber` | 国際銀行口座番号（IBAN） | ● | |
| `SortCode` | 主に英国・アイルランドの銀行・支店を識別するソートコード（プレビュー） | | ソートコードから銀行・支店を照会するため。 |
| `SWIFTCode` | 金融機関を識別する SWIFT コード（BIC） | | 公開されている金融機関のコードを照合し、決済経路を確認するため。 |
| `Organization` | 組織名 | | 出版社・企業・団体を特定し、発行元や情報源の確認に使うため。 |
| `Date` | 日付全般 | | 刊行日や記事の日付を維持し、時系列の整理や出典の確認に使うため。 |
| `ExpirationDate` | 有効期限（プレビュー） † | | 期限の比較や更新時期の判断に使うため。 |
| `CVV` | カードのセキュリティコード（CVV）（プレビュー） † | ● | |
| `PIN` | 暗証番号（PIN） † | ● | |
| `GovernmentIssuedId` | 政府機関が発行した身分証の識別子 † | ● | |
| `NationalId` | 国が付与する個人識別子 † | ● | |
| `ZipCode` | 郵便番号（ZIP Code）（プレビュー） † | ● | |
| `AzureDocumentDBAuthKey` | Azure DocumentDB の認証キー | ● | |
| `AzureIAASDatabaseConnectionAndSQLString` | Azure IaaS のデータベース接続情報・SQL 接続文字列 | ● | |
| `AzureIoTConnectionString` | Azure IoT の接続文字列 | ● | |
| `AzurePublishSettingPassword` | Azure の発行設定に含まれるパスワード | ● | |
| `AzureRedisCacheString` | Azure Redis Cache の接続文字列 | ● | |
| `AzureSAS` | Azure の共有アクセス署名（SAS） | ● | |
| `AzureServiceBusString` | Azure Service Bus の接続文字列 | ● | |
| `AzureStorageAccountGeneric` | Azure Storage アカウントに関する汎用情報 | ● | |
| `AzureStorageAccountKey` | Azure Storage アカウントキー | ● | |
| `SQLServerConnectionString` | SQL Server の接続文字列 | ● | |

## 日本

| 検出タグ | 検出する情報 | マスキング | 用途・理由 |
| --- | --- | :---: | --- |
| `JPBankAccountNumber` | 日本の銀行口座番号 | ● | |
| `JPDriversLicenseNumber` | 日本の運転免許証番号 | ● | |
| `JPMyNumberCorporate` | 日本の法人番号 | | 法人登記や公開情報を照合し、同名の法人を区別するため。 |
| `JPMyNumberPersonal` | 日本の個人番号（マイナンバー） | ● | |
| `JPPassportNumber` | 日本の旅券番号 | ● | |
| `JPResidenceCardNumber` | 日本の在留カード番号 | ● | |
| `JPResidentRegistrationNumber` | 日本の住民登録番号 | ● | |
| `JPSocialInsuranceNumber` | 日本の社会保険番号 | ● | |

## その他の国・地域

| 検出タグ | 検出する情報 | マスキング | 用途・理由 |
| --- | --- | :---: | --- |
| `ARNationalIdentityNumber` | アルゼンチンの国民識別番号 | ● | |
| `AUBankAccountNumber` | オーストラリアの銀行口座番号 | ● | |
| `AUBusinessNumber` | オーストラリアの事業者番号（ABN） | ● | |
| `AUCompanyNumber` | オーストラリアの会社番号（ACN） | ● | |
| `AUDriversLicenseNumber` | オーストラリアの運転免許証番号 | ● | |
| `AUMedicalAccountNumber` | オーストラリアの医療アカウント番号 | ● | |
| `AUPassportNumber` | オーストラリアの旅券番号 | ● | |
| `AUTaxFileNumber` | オーストラリアの納税者番号（TFN） | ● | |
| `ATIdentityCard` | オーストリアの身分証番号 | ● | |
| `ATTaxIdentificationNumber` | オーストリアの税務識別番号 | ● | |
| `ATValueAddedTaxNumber` | オーストリアの付加価値税番号 | ● | |
| `BENationalNumber` | ベルギーの全国登録番号 | ● | |
| `BENationalNumberV2` | ベルギーの全国登録番号（V2） | ● | |
| `BEValueAddedTaxNumber` | ベルギーの付加価値税番号 | ● | |
| `BRCPFNumber` | ブラジルの個人納税者登録番号（CPF） | ● | |
| `BRLegalEntityNumber` | ブラジルの法人登録番号 | ● | |
| `BRNationalIDRG` | ブラジルの身分証登録番号（RG） | ● | |
| `BGUniformCivilNumber` | ブルガリアの個人識別番号 | ● | |
| `CABankAccountNumber` | カナダの銀行口座番号 | ● | |
| `CADriversLicenseNumber` | カナダの運転免許証番号 | ● | |
| `CAHealthServiceNumber` | カナダの医療サービス番号 | ● | |
| `CAPassportNumber` | カナダの旅券番号 | ● | |
| `CAPersonalHealthIdentification` | カナダの個人医療識別番号 | ● | |
| `CASocialIdentificationNumber` | カナダの社会識別番号（プレビュー） † | ● | |
| `CASocialInsuranceNumber` | カナダの社会保険番号 | ● | |
| `CLIdentityCardNumber` | チリの身分証番号 | ● | |
| `CNResidentIdentityCardNumber` | 中国の居民身分証番号 | ● | |
| `HRIdentityCardNumber` | クロアチアの身分証番号 | ● | |
| `HRNationalIDNumber` | クロアチアの国民識別番号 | ● | |
| `HRPersonalIdentificationNumber` | クロアチアの個人識別番号 | ● | |
| `HRPersonalIdentificationOIBNumberV2` | クロアチアの個人識別番号（OIB、V2） | ● | |
| `CYIdentityCard` | キプロスの身分証番号 | ● | |
| `CYTaxIdentificationNumber` | キプロスの税務識別番号 | ● | |
| `CZPersonalIdentityNumber` | チェコの個人識別番号 | ● | |
| `CZPersonalIdentityV2` | チェコの個人識別番号（V2） | ● | |
| `DKPersonalIdentificationNumber` | デンマークの個人識別番号 | ● | |
| `DKPersonalIdentificationV2` | デンマークの個人識別番号（V2） | ● | |
| `EEPersonalIdentificationCode` | エストニアの個人識別コード | ● | |
| `EUDebitCardNumber` | EU のデビットカード番号 | ● | |
| `EUDriversLicenseNumber` | EU の運転免許証番号 | ● | |
| `EUGPSCoordinates` | EU の位置座標（GPS） | ● | |
| `EUNationalIdentificationNumber` | EU 加盟国の国民識別番号 | ● | |
| `EUPassportNumber` | EU 加盟国の旅券番号 | ● | |
| `EUSocialSecurityNumber` | EU 加盟国の社会保障番号 | ● | |
| `EUTaxIdentificationNumber` | EU 加盟国の税務識別番号 | ● | |
| `FIEuropeanHealthNumber` | フィンランドの欧州医療保険番号 | ● | |
| `FINationalID` | フィンランドの国民識別番号 | ● | |
| `FINationalIDV2` | フィンランドの国民識別番号（V2） | ● | |
| `FIPassportNumber` | フィンランドの旅券番号 | ● | |
| `FRDriversLicenseNumber` | フランスの運転免許証番号 | ● | |
| `FRHealthInsuranceNumber` | フランスの医療保険番号 | ● | |
| `FRNationalID` | フランスの国民識別番号 | ● | |
| `FRPassportNumber` | フランスの旅券番号 | ● | |
| `FRSocialSecurityNumber` | フランスの社会保障番号 | ● | |
| `FRTaxIdentificationNumber` | フランスの税務識別番号 | ● | |
| `FRValueAddedTaxNumber` | フランスの付加価値税番号 | ● | |
| `DEDriversLicenseNumber` | ドイツの運転免許証番号 | ● | |
| `DEIdentityCardNumber` | ドイツの身分証番号 | ● | |
| `DEPassportNumber` | ドイツの旅券番号 | ● | |
| `DETaxIdentificationNumber` | ドイツの税務識別番号 | ● | |
| `DEValueAddedNumber` | ドイツの付加価値税番号 | ● | |
| `GRNationalIDCard` | ギリシャの国民身分証番号 | ● | |
| `GRNationalIDV2` | ギリシャの国民識別番号（V2） | ● | |
| `GRTaxIdentificationNumber` | ギリシャの税務識別番号 | ● | |
| `HKIdentityCardNumber` | 香港の身分証番号 | ● | |
| `HUPersonalIdentificationNumber` | ハンガリーの個人識別番号 | ● | |
| `HUTaxIdentificationNumber` | ハンガリーの税務識別番号 | ● | |
| `HUValueAddedNumber` | ハンガリーの付加価値税番号 | ● | |
| `INPermanentAccount` | インドの恒久口座番号（PAN） | ● | |
| `INUniqueIdentificationNumber` | インドの固有識別番号 | ● | |
| `IDIdentityCardNumber` | インドネシアの身分証番号 | ● | |
| `IEPersonalPublicServiceNumber` | アイルランドの個人公共サービス番号（PPS） | ● | |
| `IEPersonalPublicServiceNumberV2` | アイルランドの個人公共サービス番号（PPS、V2） | ● | |
| `ILBankAccountNumber` | イスラエルの銀行口座番号 | ● | |
| `ILNationalID` | イスラエルの国民識別番号 | ● | |
| `ITDriversLicenseNumber` | イタリアの運転免許証番号 | ● | |
| `ITFiscalCode` | イタリアの税務コード | ● | |
| `ITValueAddedTaxNumber` | イタリアの付加価値税番号 | ● | |
| `LVPersonalCode` | ラトビアの個人識別コード | ● | |
| `LTPersonalCode` | リトアニアの個人識別コード | ● | |
| `LUNationalIdentificationNumberNatural` | ルクセンブルクの自然人の識別番号 | ● | |
| `LUNationalIdentificationNumberNonNatural` | ルクセンブルクの法人等の識別番号 | ● | |
| `MYIdentityCardNumber` | マレーシアの身分証番号 | ● | |
| `MTIdentityCardNumber` | マルタの身分証番号 | ● | |
| `MTTaxIDNumber` | マルタの税務識別番号 | ● | |
| `NLCitizensServiceNumber` | オランダの市民サービス番号（BSN） | ● | |
| `NLCitizensServiceNumberV2` | オランダの市民サービス番号（BSN、V2） | ● | |
| `NLTaxIdentificationNumber` | オランダの税務識別番号 | ● | |
| `NLValueAddedTaxNumber` | オランダの付加価値税番号 | ● | |
| `NZBankAccountNumber` | ニュージーランドの銀行口座番号 | ● | |
| `NZDriversLicenseNumber` | ニュージーランドの運転免許証番号 | ● | |
| `NZInlandRevenueNumber` | ニュージーランドの内国歳入庁の納税者番号 | ● | |
| `NZMinistryOfHealthNumber` | ニュージーランドの保健省の識別番号 | ● | |
| `NZSocialWelfareNumber` | ニュージーランドの社会福祉番号 | ● | |
| `NOIdentityNumber` | ノルウェーの個人識別番号 | ● | |
| `PHUnifiedMultiPurposeIDNumber` | フィリピンの統一多目的身分証番号（UMID） | ● | |
| `PLIdentityCard` | ポーランドの身分証番号 | ● | |
| `PLNationalID` | ポーランドの国民識別番号 | ● | |
| `PLNationalIDV2` | ポーランドの国民識別番号（V2） | ● | |
| `PLPassportNumber` | ポーランドの旅券番号 | ● | |
| `PLREGONNumber` | ポーランドの事業者統計登録番号（REGON） | ● | |
| `PLTaxIdentificationNumber` | ポーランドの税務識別番号 | ● | |
| `PTCitizenCardNumber` | ポルトガルの市民カード番号 | ● | |
| `PTCitizenCardNumberV2` | ポルトガルの市民カード番号（V2） | ● | |
| `PTTaxIdentificationNumber` | ポルトガルの税務識別番号 | ● | |
| `ROPersonalNumericalCode` | ルーマニアの個人識別番号 | ● | |
| `RUPassportNumberDomestic` | ロシアの国内旅券番号 | ● | |
| `RUPassportNumberInternational` | ロシアの国外渡航用旅券番号 | ● | |
| `SANationalID` | サウジアラビアの国民識別番号 | ● | |
| `SGNationalRegistrationIdentityCardNumber` | シンガポールの国民登録身分証番号（NRIC） | ● | |
| `SKPersonalNumber` | スロバキアの個人識別番号 | ● | |
| `SITaxIdentificationNumber` | スロベニアの税務識別番号 | ● | |
| `SIUniqueMasterCitizenNumber` | スロベニアの市民識別番号 | ● | |
| `ZAIdentificationNumber` | 南アフリカの個人識別番号 | ● | |
| `KRDriversLicenseNumber` | 韓国の運転免許証番号（プレビュー） † | ● | |
| `KRPassportNumber` | 韓国の旅券番号（プレビュー） † | ● | |
| `KRSocialSecurityNumber` | 韓国の社会保障番号（プレビュー） † | ● | |
| `KRResidentRegistrationNumber` | 韓国の住民登録番号 | ● | |
| `ESDNI` | スペインの国民身分証番号（DNI） | ● | |
| `ESSocialSecurityNumber` | スペインの社会保障番号 | ● | |
| `ESTaxIdentificationNumber` | スペインの税務識別番号 | ● | |
| `SENationalID` | スウェーデンの国民識別番号 | ● | |
| `SENationalIDV2` | スウェーデンの国民識別番号（V2） | ● | |
| `SEPassportNumber` | スウェーデンの旅券番号 | ● | |
| `SETaxIdentificationNumber` | スウェーデンの税務識別番号 | ● | |
| `CHSocialSecurityNumber` | スイスの社会保障番号 | ● | |
| `TWNationalID` | 台湾の身分証番号 | ● | |
| `TWPassportNumber` | 台湾の旅券番号 | ● | |
| `TWResidentCertificate` | 台湾の居留証番号 | ● | |
| `THPopulationIdentificationCode` | タイの住民識別番号 | ● | |
| `TRNationalIdentificationNumber` | トルコの国民識別番号 | ● | |
| `UAPassportNumberDomestic` | ウクライナの国内旅券番号 | ● | |
| `UAPassportNumberInternational` | ウクライナの国外渡航用旅券番号 | ● | |
| `UKDriversLicenseNumber` | 英国の運転免許証番号 | ● | |
| `UKElectoralRollNumber` | 英国の選挙人登録番号 | ● | |
| `UKNationalHealthNumber` | 英国の国民保健サービス番号（NHS） | ● | |
| `UKNationalInsuranceNumber` | 英国の国民保険番号 | ● | |
| `UKUniqueTaxpayerNumber` | 英国の納税者参照番号（UTR） | ● | |
| `USBankAccountNumber` | 米国の銀行口座番号 | ● | |
| `USDriversLicenseNumber` | 米国の運転免許証番号 | ● | |
| `DrugEnforcementAgencyNumber` | 米国の麻薬取締局の登録番号（DEA 番号） | ● | |
| `USIndividualTaxpayerIdentification` | 米国の個人納税者識別番号（ITIN） | ● | |
| `USMedicareBeneficiaryId` | 米国のメディケア受給者識別番号（プレビュー） † | ● | |
| `USSocialSecurityNumber` | 米国の社会保障番号（SSN） | ● | |
| `USUKPassportNumber` | 米国・英国の旅券番号 | ● | |

## 試験で確認する範囲

変更後の保持条件を使い、配備先の Gateway を経由してモデルに渡る本文を確認する受入試験は未実施です。

- Broker では合成した Azure Language の応答から保持タグとマスク対象を判定し、検出範囲の再利用を試験します。APIM ではヘッダーによる切り替えと、テキスト断片から元の入力に検出範囲を戻した結果を確認します。 [Broker の検出処理](../../../apps/credential-broker/credential_broker/pii_language.py) · [検査結果の再利用試験](../../../apps/credential-broker/tests/test_pii_reuse.py) · [APIM の単体試験](../../../tests/gateway/policies/test_inference_pii_masking.py)
- Azure Language の検出は、現行の API・モデルに合成テキストを送る結合試験で確認します。電話番号、カード番号、マイナンバーなどの入力に対して、返るタグと検出範囲を確認し、APIM 経由では Foundry への送信内容も確認します。
