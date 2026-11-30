// Coreが作成し、Credential Broker本体だけが使う実行IDです。
targetScope = 'resourceGroup'
param stem string
param location string
param tags object
resource runtime 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-credential-broker'
  location: location
  tags: tags
}
output identity object = { id: runtime.id, name: runtime.name, principalId: runtime.properties.principalId, clientId: runtime.properties.clientId }
