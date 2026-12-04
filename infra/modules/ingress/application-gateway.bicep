// 公開 HTTPS の入口と WAF を作り、通常の HTTP API を Firewall 経由で内部 APIM へ送ります。
// 証明書は Key Vault をマネージド ID で参照し、秘密鍵をこのファイルや出力に書きません。
// 公開入口は HTTP/HTTPS に限定し、専用 TCP/TLS リスナーは作成しません。

targetScope = 'resourceGroup'

@description('正式CLIが既存設定を照合して生成する診断設定の書き込みプロパティ。内部入力です。')
param diagnosticSettingProperties object

@minLength(1)
@description('全リソース名の製品名部分。例は egakumi です。')
param productName string
@minLength(1)
@description('同じ製品内の環境を区別する名前。test / dev / prod など。名前自体で設定は切り替えません。')
param environmentName string
@description('環境名と製品名をこの順で連結した共通名。作成と更新で同じ値を使います。')
param resourceStem string = '${environmentName}-${productName}'
@minLength(6)
@maxLength(6)
@description('同じ構築試行のAPIMと共有する、用途別WAFポリシー名の識別子。')
param wafPolicyIdentifier string
@description('このリソース群を配置する Azure リージョン。')
param location string
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object = {}
@minLength(1)
@description('この資源の NIC や内部入口を接続するサブネットの完全なリソース ID。')
param subnetId string
@minLength(1)
@description('AppGW に割り当てる Standard / Static Public IP のリソース ID。')
param publicIpId string
@description('確定した AppGW の公開 IPv4。公開 DNS の案内に使い、推測で作りません。')
param publicIpAddress string = ''
@minLength(7)
@description('内部 APIM の作成後に割り当てられたプライベート IP。UDR・許可規則の宛先に使います。')
param apimPrivateIp string
@minLength(4)
@description('内部 APIM の既定ホスト名。通常 API の Host ヘッダーとヘルスチェックに使います。')
param apimHostName string
param auditBackendIp string = ''
param auditBackendHost string = ''

var auditBackendConfigured = !empty(auditBackendHost)
var apiBackendHost = auditBackendConfigured ? auditBackendHost : apimHostName
@description('Portalの必須公開ホスト。')
@minLength(4)
param portalHostName string
@description('internal ACA環境の実VIP。AppGWからFirewall経由で接続します。')
@minLength(7)
param portalBackendIp string
@description('ACAアプリの既定FQDN。HTTPバックエンド要求のHostヘッダーに使用します。')
@minLength(4)
param portalBackendHost string
@minLength(4)
@description('利用者に案内するAPI公開FQDN。')
param publicHostName string
@minLength(25)
@description('AppGW が読む証明書 secret の URI。版を固定しない URI で更新を取り込みます。')
#disable-next-line secure-secrets-in-params // Reference URI only; no certificate bytes, password, or SAS token.
param keyVaultCertificateSecretId string

@description('FirewallのTLS検査用中間CAを発行したルートCAの公開DER証明書（Base64）。')
@minLength(1)
param firewallRootCaData string
@minLength(1)
@description('証明書参照用ユーザー割り当てマネージド ID のリソース ID。Entra アプリの ID ではありません。')
param certificateIdentityId string
@allowed(['WAF_v2', 'Standard_v2'])
@description('AppGW の SKU。WAF_v2 は公開 HTTP/HTTPS 入口の WAF を提供します。')
param skuName string = 'WAF_v2'
@minValue(0)
@maxValue(100)
@description('AppGW 自動拡張の最小インスタンス数。常時費用と耐障害性に関わります。')
param autoscaleMinCapacity int = 2
@minValue(2)
@maxValue(125)
@description('AppGW 自動拡張の最大インスタンス数。想定負荷に合わせて上限を決めます。')
param autoscaleMaxCapacity int = 5
@description('配置する可用性ゾーンの番号。空配列の場合はARMに指定を渡さず、Azureの自動配置を使います。')
param zones array = []
@allowed(['Prevention', 'Detection'])
@description('WAF の動作。Detection は検知記録、Prevention は該当要求の拒否を行います。')
param wafMode string = 'Prevention'
@minValue(8)
@maxValue(2000)
@description('WAF が受け付ける要求本文サイズの上限（KiB）。アップロードとモデル入力の設計に合わせます。')
param wafMaxRequestBodySizeInKb int = 128
@minValue(8)
@maxValue(2000)
@description('WAF が本文検査する長さ（KiB）。受入上限とは別なので両方を確認します。')
param wafRequestBodyInspectLimitInKb int = 128
@minValue(1)
@maxValue(4000)
@description('WAF のファイルアップロード上限（MiB）。モデルやサーバー側にも独自上限があります。')
param wafFileUploadLimitInMb int = 100
@description('企業固有の WAF カスタム規則。標準の検査に追加して使用します。')
param wafCustomRules array = []
@description('WAF の管理規則から除外する属性の一覧。誤検知を確認した範囲だけを指定します。')
param wafExclusions array = []
@description('正本の文書解析POST/binary契約から導出した完全パス。本文受付とMIME規則の調整をこのURIだけに適用します。')
param documentUploadPaths array = []
@description('Azure Speech正本の完全POSTパス。raw SSML/WAVの930110誤検知だけを調整し、URI/query/header/cookieは専用Block規則で検査します。')
param speechRawBodyPaths array = []
@description('公開APIの完全パスと、既存の署名付き状態参照・通話終了operationに限定したID pattern。データ欄の除外はこの一覧だけに適用します。')
param publishedApiPaths array = []
@description('WAF ログから除去する情報の追加規則。既定の認証情報除去は維持します。')
param additionalWafLogScrubbingRules array = []
@minValue(1)
@maxValue(86400)
@description('AppGW がバックエンド応答を待つ秒数。長い推論やストリーミングにも影響します。')
param backendRequestTimeoutSeconds int = 600
@secure()
param l7IngressSecret string = ''

var gatewayName = 'agw-${resourceStem}'
var gatewayId = resourceId('Microsoft.Network/applicationGateways', gatewayName)
// WAF_v2では、この構築資材が管理するWAFポリシーを作成して関連付けます。
var createWafPolicy = skuName == 'WAF_v2'
var documentPaths = filter(documentUploadPaths, path => path == '/tools/documents/v1/analyze')
var useDocumentWafPolicy = createWafPolicy && !empty(documentPaths)
// PythonのWAF reconcileと同じ正本を使用し、基盤再配備でも実測した除外を維持します。
var dataManifest = loadJsonContent('../../../apps/api-gateway/waf-data-exclusions.json')
// 入力文書のURLは自由文の7グループ除外へ分類せず、専用パスの個別931130だけを合成します。
var sourceUrlProfiles = loadJsonContent('../../../apps/api-gateway/waf-source-url-exclusions.json').profiles
var dataProfiles = map(filter(dataManifest.profiles, profile => createWafPolicy && (profile.scope == 'portal' || length(filter(profile.paths, path => contains(publishedApiPaths, path) && !contains(documentPaths, path))) > 0)), profile => {
  name: profile.name
  scope: profile.scope
  paths: profile.scope == 'portal' ? profile.paths : filter(profile.paths, path => contains(publishedApiPaths, path) && !contains(documentPaths, path))
  exclusions: profile.exclusions
})
var dataGatewayPaths = flatten(map(filter(dataProfiles, profile => profile.scope == 'gateway'), profile => profile.paths))
var dataPortalPaths = flatten(map(filter(dataProfiles, profile => profile.scope == 'portal'), profile => profile.paths))
var portalAuthCallbackPaths = filter([
  '/api/auth/callback/microsoft'
  '/api/api-auth/callback'
], path => !contains(dataPortalPaths, path))
var speechPaths = speechRawBodyPaths
var useSpeechWafPolicy = createWafPolicy && !empty(speechPaths)
// 本人確認callbackはAPIの公開一覧が空でも必要なため、構築するWAFで保護します。
var useGatewayAuthWafPolicy = createWafPolicy && !contains(dataGatewayPaths, '/auth/connections/browser/identity-callback')
// APIと本人確認callbackの完全パスにだけ、用途別のWAF調整を適用します。
var useProtocolWafPolicies = useSpeechWafPolicy || useDocumentWafPolicy || useGatewayAuthWafPolicy || !empty(dataGatewayPaths)
// WAF ログにも認証値が残らないよう、ヘッダー・cookie・引数の既知の秘密項目をマスクします。
var defaultScrubbingRules = [for variable in ['RequestHeaderNames', 'RequestCookieNames', 'RequestArgNames', 'RequestJSONArgNames', 'RequestPostArgNames']: {
  state: 'Enabled'
  matchVariable: variable
  selectorMatchOperator: 'EqualsAny'
  selector: ''
}]

// URI 別ポリシーは親の設定を継承せず置換するため、保護設定を一つの定義で共有します。
// 既定・認証・管理経路の本文上限を維持し、AI完全パスだけ下の専用設定で受付を緩和します。
var sharedWafProperties = {
    policySettings: {
      state: 'Enabled'
      mode: wafMode
      requestBodyCheck: true
      maxRequestBodySizeInKb: wafMaxRequestBodySizeInKb
      requestBodyInspectLimitInKB: wafRequestBodyInspectLimitInKb
      requestBodyEnforcement: true
      fileUploadLimitInMb: wafFileUploadLimitInMb
      fileUploadEnforcement: true
      logScrubbing: { state: 'Enabled', scrubbingRules: concat(defaultScrubbingRules, additionalWafLogScrubbingRules) }
    }
    managedRules: {
      managedRuleSets: [{ ruleSetType: 'OWASP', ruleSetVersion: '3.2', ruleGroupOverrides: [] }]
      exclusions: wafExclusions
    }
    customRules: wafCustomRules
}

// AI本文は先頭2000KiBまで検査し、超過部分は検査せず受け付けます。
// API/provider側の受付上限とは分離し、既定・認証・管理経路へは適用しません。
var aiWafPolicySettings = union(sharedWafProperties.policySettings, {
  mode: 'Prevention'
  requestBodyCheck: true
  maxRequestBodySizeInKb: 2000
  requestBodyInspectLimitInKB: 2000
  requestBodyEnforcement: false
  fileUploadEnforcement: false
})

// 既存企業ポリシーが指定されていない場合の、共通 WAF 設定です。
resource wafPolicy 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies@2024-05-01' = if (createWafPolicy) {
  name: 'wafpol-g-base-${wafPolicyIdentifier}'
  location: location
  tags: tags
  properties: sharedWafProperties
}

// HTTPSのPortalセッション値だけを、確認したSQLi誤検知の1規則から除外します。
// URI別policyはlistenerのpolicyを継承しないため、Portalの各policyにも同じ正本を合成します。
var portalSessionExclusions = loadJsonContent('../../../apps/portal/waf-session-exclusions.json')
resource portalWafPolicy 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies@2024-05-01' = if (createWafPolicy) {
  name: 'wafpol-p-base-${wafPolicyIdentifier}'
  location: location
  tags: tags
  properties: union(sharedWafProperties, {
    managedRules: union(sharedWafProperties.managedRules, {
      exclusions: union(wafExclusions, portalSessionExclusions)
    })
  })
}

// Microsoftが発行する不透明な認可コードだけを、実測したSQLi誤検知の3規則から除外します。
// PortalログインとAPI試用の各callbackの完全パスだけへ適用し、他の引数・規則とマスキングを維持します。
resource portalAuthWafPolicy 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies@2024-05-01' = if (createWafPolicy) {
  name: 'wafpol-p-auth-${wafPolicyIdentifier}'
  location: location
  tags: tags
  properties: union(sharedWafProperties, {
    managedRules: union(sharedWafProperties.managedRules, {
      exclusions: union(wafExclusions, portalSessionExclusions, [{
        matchVariable: 'RequestArgValues'
        selectorMatchOperator: 'Equals'
        selector: 'code'
        exclusionManagedRuleSets: [{
          ruleSetType: 'OWASP'
          ruleSetVersion: '3.2'
          ruleGroups: [{
            ruleGroupName: 'REQUEST-942-APPLICATION-ATTACK-SQLI'
            rules: [{ ruleId: '942430' }, { ruleId: '942440' }, { ruleId: '942450' }]
          }]
        }]
      }])
    })
  })
}

// Gatewayの本人確認callbackで、Microsoftの不透明なcode値に発生したSQLi誤検知だけを調整します。
// 専用policyは親policyを継承しないため、本文検査・ログ除去・企業追加規則を同じ設定から複製します。
// codeの引数名・state・他の引数・他の規則は除外せず、下の完全パスだけに関連付けます。
resource gatewayAuthWafPolicy 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies@2024-05-01' = if (useGatewayAuthWafPolicy) {
  name: 'wafpol-g-auth-${wafPolicyIdentifier}'
  location: location
  tags: tags
  properties: union(sharedWafProperties, {
    managedRules: union(sharedWafProperties.managedRules, {
      exclusions: concat(wafExclusions, [{
        matchVariable: 'RequestArgValues'
        selectorMatchOperator: 'Equals'
        selector: 'code'
        exclusionManagedRuleSets: [{
          ruleSetType: 'OWASP'
          ruleSetVersion: '3.2'
          ruleGroups: [{
            ruleGroupName: 'REQUEST-942-APPLICATION-ATTACK-SQLI'
            rules: [{ ruleId: '942430' }, { ruleId: '942440' }, { ruleId: '942450' }]
          }]
        }]
      }])
    })
  })
}

// 正規の SSML/WAV MIME は OWASP 3.2 の920420を調整します。正本Speechだけは
// raw本文の930110も調整し、URI/query/header/cookieのtraversalを4Blockで補完します。
// 独自MIME契約へ930110の調整を広げず、930100を含む他の管理規則を維持します。
// Allow カスタム規則で全検査を通過させず、残りの管理規則と本文検査を有効に保ちます。
// このポリシーは下の exact path にだけ適用し、他の API では 920420 を維持します。
// HTTP 方式と MIME の許可判定は、同じ契約で公開する APIM 側の操作制約が行います。
// 920470（Content-Type 構文）は無効化しません。公開 WAV は単純な audio/wav とし、
// Speech 固有の codec/samplerate は APIM の固定 backendHeaders で付けます。
// https://learn.microsoft.com/azure/web-application-firewall/ag/per-site-policies
var speechControls = loadJsonContent('../../../apps/api-gateway/waf-raw-body-controls.json')
var speechRulePriorities = filter(range(1, 100), candidate => !contains(map(wafCustomRules, rule => rule.priority), candidate))
var speechTraversalRules = [for (rule, index) in speechControls.rules: {
  name: rule.name
  priority: speechRulePriorities[index]
  ruleType: 'MatchRule'
  state: 'Enabled'
  action: 'Block'
  matchConditions: [{
    matchVariables: [{ variableName: rule.variableName }]
    operator: 'Regex'
    negationConditon: false
    matchValues: [speechControls.pattern]
    transforms: speechControls.transforms
  }]
}]
var rawBodyProperties = union(sharedWafProperties, {
  policySettings: aiWafPolicySettings
  customRules: concat(wafCustomRules, speechTraversalRules)
  managedRules: union(sharedWafProperties.managedRules, {
    managedRuleSets: [{
      ruleSetType: 'OWASP'
      ruleSetVersion: '3.2'
      ruleGroupOverrides: [{
        ruleGroupName: 'REQUEST-920-PROTOCOL-ENFORCEMENT'
        rules: [{ ruleId: '920420', state: 'Disabled' }]
      }, {
        ruleGroupName: 'REQUEST-930-APPLICATION-ATTACK-LFI'
        rules: [{ ruleId: '930110', state: 'Disabled' }]
      }]
    }]
  })
})
resource speechWafPolicy 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies@2024-05-01' = if (useSpeechWafPolicy) {
  name: 'wafpol-g-speech-${wafPolicyIdentifier}'
  location: location
  tags: tags
  properties: rawBodyProperties
}

// Gatewayアプリ配備と同名・同設定で永続化し、基盤再配備でも文書受付を失いません。
// 本文検査と受付容量を分離し、正規MIMEの920420とraw本文の930110誤検知を調整します。
// 非本文のtraversalは共通の4Blockで補完し、930100等の管理規則は維持します。
resource documentUploadWafPolicy 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies@2024-05-01' = if (useDocumentWafPolicy) {
  name: 'wafpol-g-document-upload-${wafPolicyIdentifier}'
  location: location
  tags: tags
  properties: union(rawBodyProperties, {
    managedRules: union(rawBodyProperties.managedRules, {
      exclusions: union(wafExclusions, flatten(map(filter(sourceUrlProfiles, profile => profile.name == 'g-document-upload' && profile.scope == 'gateway' && length(profile.paths) == length(documentPaths) && length(filter(documentPaths, path => !contains(profile.paths, path))) == 0), profile => profile.exclusions)))
    })
  })
}

// JSONを受けるAI用途のMIMEだけを大小文字非依存のBlock判定に置き換えます。
// Allowによる検査の短絡やraw本文用930110の調整は行いません。
// 正本は存在判定をグループで囲み、ARMの変数配列で式として評価されないようにします。
var jsonContentControls = loadJsonContent('../../../apps/api-gateway/waf-json-content-controls.json')
var jsonContentProperties = [for format in jsonContentControls.formats: {
  name: format.name
  properties: union(sharedWafProperties, {
  customRules: concat(wafCustomRules, [{
    name: jsonContentControls.rule.name
    priority: speechRulePriorities[0]
    ruleType: 'MatchRule'
    state: 'Enabled'
    action: 'Block'
    matchConditions: [{
      matchVariables: [{ variableName: jsonContentControls.rule.variableName, selector: jsonContentControls.rule.selector }]
      operator: 'Regex'
      negationConditon: false
      matchValues: [jsonContentControls.rule.presentPattern]
      transforms: jsonContentControls.rule.transforms
    }, {
      matchVariables: [{ variableName: jsonContentControls.rule.variableName, selector: jsonContentControls.rule.selector }]
      operator: 'Regex'
      negationConditon: true
      matchValues: [format.pattern]
      transforms: jsonContentControls.rule.transforms
    }]
  }])
  managedRules: union(sharedWafProperties.managedRules, {
    managedRuleSets: [{
      ruleSetType: 'OWASP'
      ruleSetVersion: '3.2'
      ruleGroupOverrides: [{
        ruleGroupName: 'REQUEST-920-PROTOCOL-ENFORCEMENT'
        rules: [{ ruleId: '920420', state: 'Disabled' }]
      }]
    }]
  })
  })
}]
var dataMimeProfiles = [for profile in dataProfiles: filter(jsonContentControls.profiles, item => item.name == profile.name && item.scope == profile.scope && length(profile.paths) > 0 && length(filter(profile.paths, path => !contains(item.paths, path))) == 0)]
var dataBaseProperties = [for (profile, index) in dataProfiles: profile.name == 'p-document-upload' && profile.scope == 'portal' && length(profile.paths) == 1 && contains(profile.paths, '/api/tools/documents')
  ? rawBodyProperties
  : length(dataMimeProfiles[index]) == 1
    ? filter(jsonContentProperties, format => format.name == dataMimeProfiles[index][0].format)[0].properties : sharedWafProperties]

// データ欄とMIMEの正本を使い、用途外の例外を動的に足しません。
var dataPolicyProperties = [for (profile, index) in dataProfiles: union(dataBaseProperties[index], {
  // 状態参照・署名チケットの制御入口には、AI本文用の容量緩和を追加しません。
  policySettings: contains(['g-document-status', 'g-realtime-ticket', 'p-document-status'], profile.name) ? union(sharedWafProperties.policySettings, { mode: 'Prevention' }) : aiWafPolicySettings
  managedRules: union(dataBaseProperties[index].managedRules, {
    exclusions: union(wafExclusions,
      profile.scope == 'portal' ? portalSessionExclusions : [], profile.exclusions,
      flatten(map(filter(sourceUrlProfiles, source => source.name == profile.name && source.scope == profile.scope && length(source.paths) == length(profile.paths) && length(filter(profile.paths, path => !contains(source.paths, path))) == 0), source => source.exclusions)))
  })
})]
resource dataWafPolicies 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies@2024-05-01' = [for (profile, index) in dataProfiles: {
  name: 'wafpol-${profile.name}-${wafPolicyIdentifier}'
  location: location
  tags: tags
  properties: dataPolicyProperties[index]
}]
var dataGatewayPathRules = map(filter(dataProfiles, profile => profile.scope == 'gateway'), profile => {
  name: 'waf-data-${profile.name}'
  properties: {
    paths: profile.paths
    firewallPolicy: { id: resourceId('Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies', 'wafpol-${profile.name}-${wafPolicyIdentifier}') }
    backendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-apim' }
    backendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-apim' }
    rewriteRuleSet: { id: '${gatewayId}/rewriteRuleSets/trusted-l7-ingress' }
  }
})
var dataPortalPathRules = map(filter(dataProfiles, profile => profile.scope == 'portal'), profile => {
  name: 'waf-data-${profile.name}'
  properties: {
    paths: profile.paths
    firewallPolicy: { id: resourceId('Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies', 'wafpol-${profile.name}-${wafPolicyIdentifier}') }
    backendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-portal' }
    backendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-portal' }
  }
})

// HTTPSを終端してWAFで検査し、入口証明を付けて内部APIM/PortalへHTTPSで再暗号化します。
resource gateway 'Microsoft.Network/applicationGateways@2024-05-01' = {
  name: gatewayName
  location: location
  tags: tags
  dependsOn: [dataWafPolicies]
  zones: empty(zones) ? null : zones
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${certificateIdentityId}': {} }
  }
  properties: {
    sku: { name: skuName, tier: skuName }
    autoscaleConfiguration: { minCapacity: autoscaleMinCapacity, maxCapacity: autoscaleMaxCapacity }
    ...(skuName == 'WAF_v2' ? { firewallPolicy: { id: wafPolicy!.id } } : {})
    enableHttp2: true
    globalConfiguration: { enableResponseBuffering: false }
    sslPolicy: { policyType: 'Predefined', policyName: 'AppGwSslPolicy20220101S' }
    sslCertificates: [{ name: 'gateway-tls', properties: { keyVaultSecretId: keyVaultCertificateSecretId } }]
    gatewayIPConfigurations: [{ name: 'agw-ipcfg', properties: { subnet: { id: subnetId } } }]
    frontendIPConfigurations: [{ name: 'agw-frontend-public', properties: { publicIPAddress: { id: publicIpId } } }]
    frontendPorts: [
      { name: 'port-80', properties: { port: 80 } }
      { name: 'port-443', properties: { port: 443 } }
    ]
    // 再配備でも旧gRPC専用L4設備を残さないよう、空の固定集合を明示します。
    listeners: []
    routingRules: []
    backendSettingsCollection: []
    rewriteRuleSets: [{
        name: 'trusted-l7-ingress'
        properties: {
          // AppGW は一つの転送規則に一つの rewrite set だけを関連付けられます。
          // HTTP経路で確認するL7入口証明を、AppGWの値で設定します。
          rewriteRules: [{
            name: 'replace-untrusted-edge-proof'
            ruleSequence: 100
            actionSet: { requestHeaderConfigurations: [{ headerName: 'X-Core-L7-Ingress', headerValue: l7IngressSecret }] }
          }]
        }
    }]
    httpListeners: concat([
      {
        name: 'listener-http'
        properties: {
          frontendIPConfiguration: { id: '${gatewayId}/frontendIPConfigurations/agw-frontend-public' }
          frontendPort: { id: '${gatewayId}/frontendPorts/port-80' }
          protocol: 'Http'
          hostName: publicHostName
        }
      }
      {
        name: 'listener-https'
        properties: {
          frontendIPConfiguration: { id: '${gatewayId}/frontendIPConfigurations/agw-frontend-public' }
          frontendPort: { id: '${gatewayId}/frontendPorts/port-443' }
          protocol: 'Https'
          hostName: publicHostName
          requireServerNameIndication: true
          sslCertificate: { id: '${gatewayId}/sslCertificates/gateway-tls' }
        }
      }


    ], map([
      { name: 'portal-http', protocol: 'Http', port: 'port-80' }
      { name: 'portal-https', protocol: 'Https', port: 'port-443' }
    ], listener => {
      name: listener.name
      properties: {
        frontendIPConfiguration: { id: '${gatewayId}/frontendIPConfigurations/agw-frontend-public' }
        frontendPort: { id: '${gatewayId}/frontendPorts/${listener.port}' }
        protocol: listener.protocol
        hostName: portalHostName
        ...(listener.protocol == 'Https' ? {
          requireServerNameIndication: true
          sslCertificate: { id: '${gatewayId}/sslCertificates/gateway-tls' }
          ...(createWafPolicy ? { firewallPolicy: { id: portalWafPolicy!.id } } : {})
        } : {})
      }
    }))
    trustedRootCertificates: [{ name: 'firewall-inspection-root', properties: { data: firewallRootCaData } }]
    backendAddressPools: concat([{
      name: 'bepool-apim'
      properties: { backendAddresses: [{ ipAddress: auditBackendConfigured ? auditBackendIp : apimPrivateIp }] }
    }], [{ name: 'bepool-portal', properties: { backendAddresses: [{ ipAddress: portalBackendIp }] } }])
    backendHttpSettingsCollection: concat([{
      name: 'behttp-apim'
      properties: {
        protocol: 'Https'
        port: 443
        cookieBasedAffinity: 'Disabled'
        requestTimeout: backendRequestTimeoutSeconds
        // V2 uses this Host override as SNI for live requests to the private IP.
        hostName: apiBackendHost
        pickHostNameFromBackendAddress: false
        trustedRootCertificates: [{ id: '${gatewayId}/trustedRootCertificates/firewall-inspection-root' }]
        probe: { id: '${gatewayId}/probes/probe-apim' }
      }
    }], [{
      name: 'behttp-portal'
      properties: {
        protocol: 'Https'
        port: 443
        cookieBasedAffinity: 'Disabled'
        // Portal waits for the same Gateway calls, including non-streaming inference.
        requestTimeout: backendRequestTimeoutSeconds
        hostName: portalBackendHost
        pickHostNameFromBackendAddress: false
        trustedRootCertificates: [{ id: '${gatewayId}/trustedRootCertificates/firewall-inspection-root' }]
        probe: { id: '${gatewayId}/probes/probe-portal' }
      }
    }])
    probes: concat([{
      name: 'probe-apim'
      properties: {
        protocol: 'Https'
        port: 443
        host: apiBackendHost
        path: auditBackendConfigured ? '/__egakumi_audit_health' : '/status-0123456789abcdef'
        interval: 30
        timeout: 30
        unhealthyThreshold: 3
        pickHostNameFromBackendHttpSettings: false
        match: { statusCodes: auditBackendConfigured ? ['200'] : ['200-399'] }
      }
    }], [{
      name: 'probe-portal'
      properties: {
        protocol: 'Https'
        port: 443
        host: portalBackendHost
        // Portal配備後は認証不要のヘルスAPIで稼働状態を判定します。
        // 初期構築の仮イメージは対象外です。認証画面への転送は正常判定に含めません。
        path: '/api/health'
        interval: 30
        timeout: 10
        unhealthyThreshold: 3
        pickHostNameFromBackendHttpSettings: false
        match: { statusCodes: ['200'] }
      }
    }])
    redirectConfigurations: concat([{
      name: 'redirect-http-to-https'
      properties: {
        redirectType: 'Temporary'
        targetListener: { id: '${gatewayId}/httpListeners/listener-https' }
        includePath: true
        includeQueryString: true
      }
    }], [{
      name: 'redirect-portal'
      properties: {
        redirectType: 'Permanent'
        targetListener: { id: '${gatewayId}/httpListeners/portal-https' }
        includePath: true
        includeQueryString: true
      }
    }])
    // プロトコル専用パスでも、既定パスでも転送先・Host・FW 経路は同じです。
    // パス別ポリシーのために L7 の信頼ヘッダー書換えを落とさないよう両方へ結びます。
    ...(useProtocolWafPolicies || createWafPolicy ? {
      urlPathMaps: concat(useProtocolWafPolicies ? [{
        name: 'pathmap-protocols'
        properties: {
          defaultBackendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-apim' }
          defaultBackendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-apim' }
          defaultRewriteRuleSet: { id: '${gatewayId}/rewriteRuleSets/trusted-l7-ingress' }
          pathRules: concat(dataGatewayPathRules, useGatewayAuthWafPolicy ? [{
            name: 'credential-identity-callback'
            properties: {
              paths: ['/auth/connections/browser/identity-callback']
              firewallPolicy: { id: gatewayAuthWafPolicy!.id }
              backendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-apim' }
              backendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-apim' }
              rewriteRuleSet: { id: '${gatewayId}/rewriteRuleSets/trusted-l7-ingress' }
            }
          }] : [], useSpeechWafPolicy ? [{
            name: 'speech'
            properties: {
              paths: speechPaths
              firewallPolicy: { id: speechWafPolicy!.id }
              backendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-apim' }
              backendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-apim' }
              rewriteRuleSet: { id: '${gatewayId}/rewriteRuleSets/trusted-l7-ingress' }
            }
          }] : [], useDocumentWafPolicy ? [{
            name: 'document-analysis-upload'
            properties: {
              paths: documentPaths
              firewallPolicy: { id: documentUploadWafPolicy!.id }
              backendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-apim' }
              backendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-apim' }
              rewriteRuleSet: { id: '${gatewayId}/rewriteRuleSets/trusted-l7-ingress' }
            }
          }] : [])
        }
      }] : [], createWafPolicy ? [{
        name: 'pathmap-portal-auth'
        properties: {
          defaultBackendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-portal' }
          defaultBackendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-portal' }
          pathRules: concat(dataPortalPathRules, empty(portalAuthCallbackPaths) ? [] : [{
            name: 'microsoft-auth-callback'
            properties: {
              paths: portalAuthCallbackPaths
              firewallPolicy: { id: portalAuthWafPolicy!.id }
              backendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-portal' }
              backendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-portal' }
            }
          }])
        }
      }] : [])
    } : {})
    requestRoutingRules: concat([
      {
        name: 'rule-http-to-https'
        properties: {
          ruleType: 'Basic'
          priority: 100
          httpListener: { id: '${gatewayId}/httpListeners/listener-http' }
          redirectConfiguration: { id: '${gatewayId}/redirectConfigurations/redirect-http-to-https' }
        }
      }
      {
        name: 'rule-https-to-apim'
        properties: {
          ruleType: useProtocolWafPolicies ? 'PathBasedRouting' : 'Basic'
          priority: 200
          httpListener: { id: '${gatewayId}/httpListeners/listener-https' }
          ...(useProtocolWafPolicies ? { urlPathMap: { id: '${gatewayId}/urlPathMaps/pathmap-protocols' } } : {
            backendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-apim' }
            backendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-apim' }
            rewriteRuleSet: { id: '${gatewayId}/rewriteRuleSets/trusted-l7-ingress' }
          })
        }
      }


    ], [
      {
        name: 'rule-portal-redirect'
        properties: {
          ruleType: 'Basic'
          priority: 110
          httpListener: { id: '${gatewayId}/httpListeners/portal-http' }
          redirectConfiguration: { id: '${gatewayId}/redirectConfigurations/redirect-portal' }
        }
      }
      {
        name: 'rule-portal-https'
        properties: {
          ruleType: createWafPolicy ? 'PathBasedRouting' : 'Basic'
          priority: 210
          httpListener: { id: '${gatewayId}/httpListeners/portal-https' }
          ...(createWafPolicy ? { urlPathMap: { id: '${gatewayId}/urlPathMaps/pathmap-portal-auth' } } : {
            backendAddressPool: { id: '${gatewayId}/backendAddressPools/bepool-portal' }
            backendHttpSettings: { id: '${gatewayId}/backendHttpSettingsCollection/behttp-portal' }
          })
        }
      }
    ])
  }
}

// 既存のWAF監査経路を保持します。Accessは別設定へ分け、生queryのStorage直送を防ぎます。
resource logs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: gateway
  name: 'diag-${resourceStem}-agw'
  properties: diagnosticSettingProperties['agw-logs']
}

// AccessはLAWでqueryを除去してからexportします。WAFの同一Storage重複設定を作りません。
resource accessLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (skuName == 'WAF_v2') {
  scope: gateway
  name: 'diag-${resourceStem}-agw-access'
  properties: diagnosticSettingProperties['agw-access']
}

// AppGW の数値メトリックを Workspace へ出力します。
resource metrics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: gateway
  name: 'diag-${resourceStem}-agw-metrics'
  properties: diagnosticSettingProperties['agw-metrics']
}

output applicationGateway object = {
  id: gateway.id
  name: gateway.name
  publicIpId: publicIpId
  publicIp: publicIpAddress
  publicUrl: 'https://${publicHostName}'
  wafPolicyId: skuName == 'WAF_v2' ? wafPolicy!.id : ''
}
