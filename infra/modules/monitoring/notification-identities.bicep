// 第08章の実行用とイメージ取得用の ID を ID 専用リソースグループに作成する。
targetScope = 'resourceGroup'

param names object
param location string
param tags object

resource monitor 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: names.monitor
  location: location
  tags: tags
}
resource sender 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: names.sender
  location: location
  tags: tags
}
resource monitorPull 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: names.monitorPull
  location: location
  tags: tags
}
resource senderPull 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: names.senderPull
  location: location
  tags: tags
}

output monitor object = {
  id: monitor.id
  clientId: monitor.properties.clientId
  principalId: monitor.properties.principalId
}
output sender object = {
  id: sender.id
  clientId: sender.properties.clientId
  principalId: sender.properties.principalId
}
output monitorPull object = {
  id: monitorPull.id
  principalId: monitorPull.properties.principalId
}
output senderPull object = {
  id: senderPull.id
  principalId: senderPull.properties.principalId
}
