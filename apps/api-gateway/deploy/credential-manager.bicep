// 準備済みのフェデレーション対応プロバイダーに固定の接続とアクセスポリシーを作成します。
targetScope = 'resourceGroup'

param apimName string
@minLength(36)
@maxLength(36)
param apimPrincipalId string
@minLength(1)
@maxLength(256)
param providerName string
param tenantId string
param connectionNames string[]

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = { name: apimName }
resource provider 'Microsoft.ApiManagement/service/authorizationProviders@2025-09-01-preview' existing = {
  parent: apim
  name: providerName
}

// OAuthの本人同意とトークン交換はCredential Managerが行います。
resource connections 'Microsoft.ApiManagement/service/authorizationProviders/authorizations@2025-09-01-preview' = [for connectionName in connectionNames: {
  parent: provider
  name: connectionName
  properties: {
    authorizationType: 'OAuth2'
    oauth2grantType: 'AuthorizationCodeWithFederatedIdentityCredentials'
  }
}]
resource apimAccessPolicies 'Microsoft.ApiManagement/service/authorizationProviders/authorizations/accessPolicies@2024-05-01' = [for (connectionName, index) in connectionNames: {
  parent: connections[index]
  name: apimPrincipalId
  properties: {
    objectId: apimPrincipalId
    tenantId: tenantId
  }
}]

output providerId string = provider.id
output connectionIds array = [for (connectionName, index) in connectionNames: connections[index].id]
output accessPolicyIds array = [for (connectionName, index) in connectionNames: apimAccessPolicies[index].id]
