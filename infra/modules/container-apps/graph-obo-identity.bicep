// Graph OBOのクライアント認証に使用する専用IDです。
targetScope = 'resourceGroup'

param stem string
param location string
param tags object

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-graph-obo'
  location: location
  tags: tags
}

output identity object = {
  id: identity.id
  clientId: identity.properties.clientId
  principalId: identity.properties.principalId
}
