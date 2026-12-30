// svc の既存 APIM に専用の WebSocket API を追加する。
// PII 接続用の名前付きの値と共通フラグメントは呼び出し元が先に配備する。
targetScope = 'resourceGroup'

import { socketName } from 'websocket.bicep'

param apimName string
@minLength(1)
@maxLength(253)
param backendHost string
param entraEnabled bool
param released bool

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = { name: apimName }

// 接続先の任意 URL は受け付けない。ホストは配備対象の ACA から呼び出し元が取得する。
var host = toLower(backendHost)
var invalid = filter(range(0, length(host)), i => !contains('abcdefghijklmnopqrstuvwxyz0123456789.-', substring(host, i, 1)))
var invalidLabels = filter(split(host, '.'), label => empty(label) || length(label) > 63 || startsWith(label, '-') || endsWith(label, '-'))
var target = empty(invalid) && empty(invalidLabels) && endsWith(host, '.azurecontainerapps.io') ? host : fail('Use the internal PII app FQDN.')

module prepare 'websocket.bicep' = {
  name: 'apim-prepare-responses-ws'
  params: { apimName: apim.name }
}

var metadata = loadJsonContent('settings.json')
var settings = base64(format('websocket\n{0}\n{1}', string(metadata.audit), string(metadata.control)))

// APIM が改行を空白に変えても行コメントでコードが隠れないようにする。
func xmlSource(source string) string => replace(replace(replace(replace(join(filter(split(replace(source, '\r\n', '\n'), '\n'), line => !startsWith(trim(line), '//')), '\n'), '&', '&amp;'), '<', '&lt;'), '>', '&gt;'), '"', '&quot;')
var piiSource = loadTextContent('../policies/fragments/request/core-pii-masking/core-pii-masking.cs')
var piiControl = first(split(last(split(piiSource, '// BEGIN control')), '// END control'))
var piiXml = replace(loadTextContent('../policies/snippets/request/pii-relay/control.xml'), '__PII_RELAY_CONTROL_CSHARP__', xmlSource(piiControl))
var retrySource = loadTextContent('../policies/snippets/quota/rate-limit-error/rate-limit-error.cs')
var retryTemplate = loadTextContent('../policies/snippets/quota/rate-limit-error/rate-limit-error.xml')
var retryXml = replace(replace(replace(replace(retryTemplate, '<fragment>', ''), '</fragment>', ''), '__RATE_LIMIT_ERROR_RETRY_AFTER_CSHARP__', xmlSource(retrySource)), '__GATEWAY_TELEMETRY_XML__', '<include-fragment fragment-id="core-gateway-telemetry" />')
var handshake = replace(replace(replace(loadTextContent('handshake.xml'), '__API_SETTINGS_BASE64__', settings), '__PII_CONTROL_XML__', piiXml), '__RATE_LIMIT_ERROR_XML__', retryXml)
var policy = replace(replace(replace(handshake, '__PII_HOST__', target), '__ENTRA_ENABLED__', entraEnabled ? 'true' : 'false'), '__KEY_ENABLED__', released ? 'true' : 'false')

resource handshakePolicy 'Microsoft.ApiManagement/service/apis/operations/policies@2024-05-01' = {
  name: '${apim.name}/${socketName}/onHandshake/policy'
  properties: { format: 'rawxml', value: policy }
  dependsOn: [prepare]
}

// 接続先は閉鎖したままにする。配備 CLI が認証・所属・経路の読戻し後に開通する。

// 通常公開の API 一覧を管理する Product とは分離し、この API だけの本人認証を有効にする。
resource employees 'Microsoft.ApiManagement/service/products@2024-05-01' = if (entraEnabled) {
  parent: apim
  name: 'core-responses-relay-users'
  properties: {
    displayName: 'Internal Responses relay'
    description: 'core-owned-responses-relay-v1'
    subscriptionRequired: false
    state: 'notPublished'
  }
}

resource employeePolicy 'Microsoft.ApiManagement/service/products/policies@2024-05-01' = if (entraEnabled) {
  parent: employees
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: '<policies><inbound><base /></inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>'
  }
}

resource bearer 'Microsoft.ApiManagement/service/products/apis@2024-05-01' = if (entraEnabled) {
  parent: employees
  name: socketName
  dependsOn: [employeePolicy, handshakePolicy]
}

resource subscription 'Microsoft.ApiManagement/service/products/apis@2024-05-01' = if (released) {
  name: '${apim.name}/released-apis/${socketName}'
  dependsOn: [handshakePolicy]
}
