// 共通ログイン窓口が、指定した Credential Manager provider 内に本人接続を作る権限です。
targetScope = 'resourceGroup'
param apimName string
param providerName string
param brokerPrincipalId string
param reconcilePrincipalId string
param roleIds object

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = { name: apimName }
resource provider 'Microsoft.ApiManagement/service/authorizationProviders@2024-05-01' existing = {
  parent: apim
  name: providerName
}
var assignments = [
  { principalId: brokerPrincipalId, roleId: roleIds.broker }
  { principalId: reconcilePrincipalId, roleId: roleIds.reconcile }
]
resource connectionRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for assignment in assignments: {
  scope: provider
  name: guid(provider.id, assignment.principalId, assignment.roleId)
  properties: { roleDefinitionId: assignment.roleId, principalId: assignment.principalId, principalType: 'ServicePrincipal' }
}]
