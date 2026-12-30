// 監査・維持管理 Storage の Blob 接続用 PE を常設します。Storage 本体の設定は変更しません。
// 全NICの割当IPを後続NSGへ渡し、DNSのVNetリンクはNSGとAレコードの準備後に別モジュールで有効化します。
targetScope = 'resourceGroup'

param resourcePrefix string
param location string
param tags object = {}
@description('構築したPrivate EndpointサブネットのID。')
param pepSubnetId string
@description('構築した監査Storageの出力。各保存先の実IDを使います。')
param auditStorage object
param foundryAuditCollectors array = []
param maintenanceStorageId string

var archive = loadJsonContent('audit-archive.json')
var collectors = concat([
  { key: 'collectPlatform', suffix: archive.collectors.collectPlatform.endpointSuffix }
  { key: 'collectDocumentIntelligence', suffix: archive.collectors.collectDocumentIntelligence.endpointSuffix }
], map(foundryAuditCollectors, collector => { key: collector.key, suffix: collector.endpointSuffix }), [
  { key: 'maintenance', suffix: 'ops' }
])
var maintenanceIndex = length(collectors) - 1

// 同じサブネットを参照するPEの作成は順に行います。
@batchSize(1)
resource endpoints 'Microsoft.Network/privateEndpoints@2025-01-01' = [for collector in collectors: {
  name: 'pep-${resourcePrefix}-${collector.suffix}'
  location: location
  tags: tags
  properties: {
    customNetworkInterfaceName: 'nic-${resourcePrefix}-${collector.suffix}'
    subnet: { id: pepSubnetId }
    privateLinkServiceConnections: [{
      name: 'blob'
      properties: {
        privateLinkServiceId: collector.key == 'maintenance' ? maintenanceStorageId : auditStorage[collector.key].id
        groupIds: ['blob']
      }
    }]
  }
}]

// PEが返したNICを全件読み、複数のNIC/IPを切り捨てません。
@batchSize(1)
module addresses '../network/private-endpoint-addresses.bicep' = [for (collector, index) in collectors: {
  name: '${resourcePrefix}-${collector.suffix}-addresses'
  params: { privateEndpointNicIds: map(endpoints[index].properties.networkInterfaces, nic => nic.id) }
}]

output maintenanceEndpoint object = {
  id: endpoints[maintenanceIndex].id
  privateIps: union([], flatten(addresses[maintenanceIndex].outputs.privateIpsByNic))
}

output additionalPrivateEndpoints array = [for (collector, index) in foundryAuditCollectors: {
  key: collector.key
  value: {
    id: endpoints[index + 2].id
    storageAccountId: auditStorage[collector.key].id
    networkInterfaceIds: map(endpoints[index + 2].properties.networkInterfaces, nic => nic.id)
    privateIps: union([], flatten(addresses[index + 2].outputs.privateIpsByNic))
  }
}]

output privateEndpoints object = {
  collectPlatform: {
    id: endpoints[0].id
    storageAccountId: auditStorage.collectPlatform.id
    networkInterfaceIds: map(endpoints[0].properties.networkInterfaces, nic => nic.id)
    privateIps: union([], flatten(addresses[0].outputs.privateIpsByNic))
  }
  collectDocumentIntelligence: {
    id: endpoints[1].id
    storageAccountId: auditStorage.collectDocumentIntelligence.id
    networkInterfaceIds: map(endpoints[1].properties.networkInterfaces, nic => nic.id)
    privateIps: union([], flatten(addresses[1].outputs.privateIpsByNic))
  }
}
