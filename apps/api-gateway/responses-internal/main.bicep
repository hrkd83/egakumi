// svc の既存 APIM が持つ共通認証・利用枠・PII・監査フラグメントを利用する。
// 利用者向け Product との関連付けは設定を読み戻した後の別工程とする。
targetScope = 'resourceGroup'

import { socketName, socketProperties } from 'websocket.bicep'

param apimName string

@minLength(1)
@maxLength(63)
param foundryResourceName string

@minLength(36)
@maxLength(36)
param auditRelayClientId string

@minLength(36)
@maxLength(36)
param auditRelayPrincipalId string

@description('両ポリシーの配備が成功した場合に限り、WebSocket の接続先を Foundry に切り替える。')
param connectFoundry bool = false

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = { name: apimName }

module closeSocket 'websocket.bicep' = {
  name: 'apim-close-responses-ws'
  params: { apimName: apim.name }
}

func xmlText(value string) string => replace(replace(replace(replace(value, '&', '&amp;'), '<', '&lt;'), '>', '&gt;'), '"', '&quot;')

var callerTemplate = replace(loadTextContent('caller.xml'), '{GATEWAY_TENANT}', '{{core-entra-tenant-id}}')
var caller = replace(replace(replace(replace(callerTemplate, '<fragment>', ''), '</fragment>', ''),
  '__RELAY_CLIENT_ID__', xmlText(auditRelayClientId)), '__RELAY_PRINCIPAL_ID__', xmlText(auditRelayPrincipalId))

// core-api-settings の仕様に従い、API 種別、監査 JSON、制御 JSON を改行で区切る。
var commonAudit = {
  serviceClass: 'platform'
  operationBackends: {}
  llmOperationIds: []
  websocketModel: ''
  targetAgent: ''
}
var guardAudit = union(commonAudit, {
  backendService: 'responsesGuard'
  backendAuthentication: 'none'
  measurementRole: 'facade'
})
var socketAudit = union(commonAudit, {
  backendService: 'foundryOpenAi'
  backendAuthentication: 'managedIdentity'
  measurementRole: 'execution'
})
var guardControl = {
  operationId: ''
  operationConstraints: {
    'responses-create': {
      kind: 'statelessResponses'
      bodyFormat: 'json'
      maxRequestBytes: 33554432 // 中継の 1 メッセージ上限 32 MiB
    }
  }
  inputContracts: { 'responses-create': {} }
  piiMaskingOperations: { 'responses-create': 'responses' }
}
var socketControl = {
  operationId: ''
  operationConstraints: { onHandshake: {} }
}
var guardSettings = base64(format('http\n{0}\n{1}', string(guardAudit), string(guardControl)))
var socketSettings = base64(format('websocket\n{0}\n{1}', string(socketAudit), string(socketControl)))
var guardXml = replace(replace(loadTextContent('guard.xml'), '__INTERNAL_CALLER__', caller), '__API_SETTINGS_BASE64__', guardSettings)
var inference = loadJsonContent('../apis/openai-inference-v1.json')
var handshakeTemplate = replace(loadTextContent('handshake.xml'), '__FOUNDRY_AUDIENCE__', xmlText(inference.backendAudience))
var handshakeXml = replace(replace(handshakeTemplate, '__INTERNAL_CALLER__', caller), '__API_SETTINGS_BASE64__', socketSettings)

// 判定用の HTTP API に推論先を設定しない。操作を作る前に API ポリシーを設定する。
resource guardApi 'Microsoft.ApiManagement/service/apis@2025-09-01-preview' = {
  parent: apim
  name: 'core-responses-guard'
  properties: {
    displayName: 'Internal Responses guard'
    apiRevision: '1'
    path: 'internal/responses-guard'
    type: 'http'
    protocols: ['https']
    subscriptionRequired: true
    subscriptionKeyParameterNames: { header: 'api-key', query: 'subscription-key' }
  }
  dependsOn: [closeSocket]
}

resource guardPolicy 'Microsoft.ApiManagement/service/apis/policies@2024-05-01' = {
  parent: guardApi
  name: 'policy'
  properties: { format: 'rawxml', value: guardXml }
}

resource guardOperation 'Microsoft.ApiManagement/service/apis/operations@2024-05-01' = {
  parent: guardApi
  name: 'responses-create'
  properties: {
    displayName: 'Check and mask a Responses request'
    method: 'POST'
    urlTemplate: '/'
    templateParameters: []
  }
  dependsOn: [guardPolicy]
}

// onHandshake は WebSocket API が自動作成する。操作のポリシーだけを設定する。
resource handshakePolicy 'Microsoft.ApiManagement/service/apis/operations/policies@2024-05-01' = {
  name: '${apim.name}/${socketName}/onHandshake/policy'
  properties: { format: 'rawxml', value: handshakeXml }
  dependsOn: [guardOperation]
}

// 接続先のラベルを制限し、URL、ポート、別のドメインやパスの指定を受け付けない。
var invalidCharacters = filter(range(0, length(foundryResourceName)), i => !contains('abcdefghijklmnopqrstuvwxyz0123456789-', toLower(substring(foundryResourceName, i, 1))))
var validName = empty(invalidCharacters) && !startsWith(foundryResourceName, '-') && !endsWith(foundryResourceName, '-')

resource connectedSocket 'Microsoft.ApiManagement/service/apis@2025-09-01-preview' = if (connectFoundry && validName) {
  parent: apim
  name: socketName
  properties: union(socketProperties, { serviceUrl: 'wss://${foundryResourceName}.openai.azure.com/openai/v1/responses' })
  dependsOn: [handshakePolicy]
}
