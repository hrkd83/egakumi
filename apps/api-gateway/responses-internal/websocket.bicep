// 初回作成時・再配備時とも、onHandshake の適用前には PII 専用 ACA へ接続しない。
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
  serviceUrl: 'wss://disabled.invalid/internal/responses-ws'
}

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = { name: apimName }

resource closedSocket 'Microsoft.ApiManagement/service/apis@2025-09-01-preview' = {
  parent: apim
  name: socketName
  properties: socketProperties
}
