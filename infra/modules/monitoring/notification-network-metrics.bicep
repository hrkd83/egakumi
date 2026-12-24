targetScope = 'resourceGroup'
param gatewayId string
param firewallId string
param principalId string
param metricRoleId string

resource gateway 'Microsoft.Network/applicationGateways@2024-05-01' existing = {
  name: last(split(gatewayId, '/'))
}
resource firewall 'Microsoft.Network/azureFirewalls@2025-01-01' existing = {
  name: last(split(firewallId, '/'))
}

var reader = {
  roleDefinitionId: metricRoleId
  principalId: principalId
  principalType: 'ServicePrincipal'
}

resource gatewayMetrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: gateway
  name: guid(gateway.id, principalId, metricRoleId)
  properties: reader
}

resource firewallMetrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: firewall
  name: guid(firewall.id, principalId, metricRoleId)
  properties: reader
}
