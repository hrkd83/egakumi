// 独立した ID は id RG に配置し、イメージ取得権をアプリの実行 ID から分ける。
targetScope = 'resourceGroup'
param stem string

var tags = resourceGroup().tags ?? {}
var owned = resourceGroup().name == 'rg-${stem}-id' && tags.?module == 'id' && stem == '${tags['azd-env-name']}-${tags['azd-product']}'
var targetStem = owned ? stem : fail('PII identity group mismatch')

resource runtime 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${targetStem}-pii'
  location: resourceGroup().location
  tags: tags
}
resource pull 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${targetStem}-pii-pull'
  location: resourceGroup().location
  tags: tags
}

output runtimeIdentity object = {
  id: runtime.id
  clientId: runtime.properties.clientId
  principalId: runtime.properties.principalId
}
output pullIdentity object = {
  id: pull.id
  principalId: pull.properties.principalId
}
