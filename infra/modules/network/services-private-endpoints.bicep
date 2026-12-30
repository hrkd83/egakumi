// AI アカウントと Key Vault に、VNet 内のプライベート IP を持つ入口を作成します。
// DNS の名前を Private Endpoint の IP に解決できるよう、サービス別の Private DNS Zone を関連付けます。
// 実際に割り当てられた全 IP を出力し、後続の NSG が一部の IP だけ許可する抜けを防ぎます。

targetScope = 'resourceGroup'

@description('ネットワーク資源に付ける共通名。製品名と環境名から作ります。')
param resourcePrefix string
@description('このリソース群を配置する Azure リージョン。')
param location string
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object
@description('AI アカウントと Key Vault の Private Endpoint 専用サブネット ID。')
param privateEndpointSubnetId string
@description('サービスごとの Private DNS Zone ID。PE の DNS レコード登録先に使います。')
param privateDnsZoneIds object
@description('接続する Foundry・Key Vault 等の完全なリソース ID。名前から推測せず出力を受け取ります。')
param serviceResourceIds object

var foundryPrivateDnsZoneConfigs = [
  { name: 'cognitive', properties: { privateDnsZoneId: privateDnsZoneIds.foundryCognitive } }
  { name: 'openai', properties: { privateDnsZoneId: privateDnsZoneIds.foundryOpenAi } }
  { name: 'services', properties: { privateDnsZoneId: privateDnsZoneIds.foundryServices } }
]

// 言語用 Foundry の入口を作成。複数 API 群の IP を１個と決めつけないでください。
resource foundryLanguagePe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pep-${resourcePrefix}-foundry-language'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-foundry-language'
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [{
      name: 'foundry'
      properties: { privateLinkServiceId: serviceResourceIds.foundryLanguage, groupIds: ['account'] }
    }]
  }
}
// Foundry の各 API 群用 Private DNS Zone に、PE のレコードを関連付けます。
resource foundryLanguagePeDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: foundryLanguagePe
  name: 'default'
  properties: { privateDnsZoneConfigs: foundryPrivateDnsZoneConfigs }
}

// 別のアカウント名ごとにレコードが登録されるため、３つの DNS Zone を共有できます。
resource foundryAudioPe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pep-${resourcePrefix}-foundry-audio'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-foundry-audio'
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [{
      name: 'foundry'
      properties: { privateLinkServiceId: serviceResourceIds.foundryAudio, groupIds: ['account'] }
    }]
  }
}
resource foundryAudioPeDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: foundryAudioPe
  name: 'default'
  properties: { privateDnsZoneConfigs: foundryPrivateDnsZoneConfigs }
}

resource foundryCreativePe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pep-${resourcePrefix}-foundry-creative'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-foundry-creative'
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [{
      name: 'foundry'
      properties: { privateLinkServiceId: serviceResourceIds.foundryCreative, groupIds: ['account'] }
    }]
  }
}
resource foundryCreativePeDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: foundryCreativePe
  name: 'default'
  properties: { privateDnsZoneConfigs: foundryPrivateDnsZoneConfigs }
}

resource foundryWorkflowPe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pep-${resourcePrefix}-foundry-workflow'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-foundry-workflow'
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [{
      name: 'foundry'
      properties: { privateLinkServiceId: serviceResourceIds.foundryWorkflow, groupIds: ['account'] }
    }]
  }
}
resource foundryWorkflowPeDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: foundryWorkflowPe
  name: 'default'
  properties: { privateDnsZoneConfigs: foundryPrivateDnsZoneConfigs }
}

resource documentPe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pep-${resourcePrefix}-foundry-document'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-foundry-document'
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [{
      name: 'document'
      properties: { privateLinkServiceId: serviceResourceIds.documentIntelligence, groupIds: ['account'] }
    }]
  }
}
// Document Intelligence 専用の Cognitive Services エンドポイントを解決します。
resource documentPeDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: documentPe
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [{ name: 'cognitive', properties: { privateDnsZoneId: privateDnsZoneIds.foundryCognitive } }]
  }
}

// 証明書・secret の読書きに使う Key Vault のプライベート入口。
resource vaultPe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pep-${resourcePrefix}-kv'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-kv'
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [{
      name: 'vault'
      properties: { privateLinkServiceId: serviceResourceIds.keyVault, groupIds: ['vault'] }
    }]
  }
}
// Key Vault の標準 Private Link DNS Zone と関連付けます。
resource vaultPeDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: vaultPe
  name: 'default'
  properties: { privateDnsZoneConfigs: [{ name: 'vault', properties: { privateDnsZoneId: privateDnsZoneIds.keyVault } }] }
}

resource apimVaultPe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: 'pep-${resourcePrefix}-kv-api'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-kv-api'
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [{
      name: 'vault'
      properties: { privateLinkServiceId: serviceResourceIds.apimVault, groupIds: ['vault'] }
    }]
  }
}
resource apimVaultPeDns 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: apimVaultPe
  name: 'default'
  properties: { privateDnsZoneConfigs: [{ name: 'vault', properties: { privateDnsZoneId: privateDnsZoneIds.keyVault } }] }
}

// PE が返す実 NIC の ID を使います。NIC 名や IP を subnet 名等から推測しません。
// NIC は PE 作成中に Azure が生成するため、後段 module の入力として渡します。
// 同じ deployment の静的 existing NIC 参照は、PE 完了前に評価され得るため使いません。
var foundryLanguageNicIds = map(foundryLanguagePe.properties.networkInterfaces, nic => nic.id)
var foundryAudioNicIds = map(foundryAudioPe.properties.networkInterfaces, nic => nic.id)
var foundryCreativeNicIds = map(foundryCreativePe.properties.networkInterfaces, nic => nic.id)
var foundryWorkflowNicIds = map(foundryWorkflowPe.properties.networkInterfaces, nic => nic.id)
var documentNicIds = map(documentPe.properties.networkInterfaces, nic => nic.id)
var vaultNicIds = map(vaultPe.properties.networkInterfaces, nic => nic.id)
var apimVaultNicIds = map(apimVaultPe.properties.networkInterfaces, nic => nic.id)
// 実行時に判明する ID を module 引数にすることで、PE 完了後に NIC を読みます。
// module は既存 NIC の参照だけを行い、新しい NIC や Private Endpoint は作りません。
module foundryLanguageAddresses './private-endpoint-addresses.bicep' = {
  name: 'foundry-language-private-endpoint-addresses'
  params: { privateEndpointNicIds: foundryLanguageNicIds }
}
module foundryAudioAddresses './private-endpoint-addresses.bicep' = {
  name: 'foundry-audio-private-endpoint-addresses'
  params: { privateEndpointNicIds: foundryAudioNicIds }
}
module foundryCreativeAddresses './private-endpoint-addresses.bicep' = {
  name: 'foundry-creative-private-endpoint-addresses'
  params: { privateEndpointNicIds: foundryCreativeNicIds }
}
module foundryWorkflowAddresses './private-endpoint-addresses.bicep' = {
  name: 'foundry-workflow-private-endpoint-addresses'
  params: { privateEndpointNicIds: foundryWorkflowNicIds }
}
module documentAddresses './private-endpoint-addresses.bicep' = {
  name: 'foundry-document-private-endpoint-addresses'
  params: { privateEndpointNicIds: documentNicIds }
}
module vaultAddresses './private-endpoint-addresses.bicep' = {
  name: 'vault-private-endpoint-addresses'
  params: { privateEndpointNicIds: vaultNicIds }
}
module apimVaultAddresses './private-endpoint-addresses.bicep' = {
  name: 'apim-vault-private-endpoint-addresses'
  params: { privateEndpointNicIds: apimVaultNicIds }
}

// 複数 NIC の IP 配列を平坦化し、重複を除いて後続 NSG にすべて渡します。
output languagePrivateIps array = union([], flatten(foundryLanguageAddresses.outputs.privateIpsByNic))
output creativePrivateIps array = union([], flatten(foundryCreativeAddresses.outputs.privateIpsByNic))
output foundryPrivateIps array = union(
  [],
  flatten(foundryLanguageAddresses.outputs.privateIpsByNic),
  flatten(foundryAudioAddresses.outputs.privateIpsByNic),
  flatten(foundryCreativeAddresses.outputs.privateIpsByNic),
  flatten(foundryWorkflowAddresses.outputs.privateIpsByNic),
  flatten(documentAddresses.outputs.privateIpsByNic)
)
output keyVaultPrivateIps array = union([], flatten(vaultAddresses.outputs.privateIpsByNic))
output apimKeyVaultPrivateIps array = union([], flatten(apimVaultAddresses.outputs.privateIpsByNic))
