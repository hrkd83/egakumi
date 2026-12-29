// 初回も再配備時も、ポリシーを更新する前に必ず接続先を閉じる。
// このモジュール単独では実際の推論先を指定できない。
targetScope = 'resourceGroup'

param apimName string

@export()
var socketName = 'core-responses-ws'

@export()
var socketProperties = {
  displayName: 'Internal Responses WebSocket'
  apiRevision: '1'
  path: 'internal/responses-ws'
  type: 'websocket'
  protocols: ['wss']
  subscriptionRequired: true
  subscriptionKeyParameterNames: { header: 'api-key', query: 'subscription-key' }
  serviceUrl: 'wss://disabled.invalid/openai/v1/responses'
}

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = { name: apimName }

resource closedSocket 'Microsoft.ApiManagement/service/apis@2025-09-01-preview' = {
  parent: apim
  name: socketName
  properties: socketProperties
}
