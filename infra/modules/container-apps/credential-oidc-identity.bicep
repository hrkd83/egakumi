// Brokerの認可コード交換で使用する専用のユーザー割り当てマネージドIDです。
targetScope = 'resourceGroup'
param stem string
param location string
param tags object

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-credential-oidc'
  location: location
  tags: tags
}

output identity object = {
  id: identity.id
  name: identity.name
  clientId: identity.properties.clientId
  principalId: identity.properties.principalId
}
