// 対向NSGの完成後にBlobのPrivate DNS Zone Groupを登録します。
// 自動管理されるAレコードは既存参照として実際に読み、VNetリンクの前段へ返します。
targetScope = 'resourceGroup'

param tags object = {}
param auditStorage object
param privateEndpoints object
param collectorKeys string[] = ['collectPlatform', 'collectDocumentIntelligence']

resource zone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.blob.${environment().suffixes.storage}'
  location: 'global'
  tags: tags
}

// 同じZoneへのAレコード登録を直列に処理します。
@batchSize(1)
resource zoneGroups 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2025-01-01' = [for key in collectorKeys: {
  name: '${last(split(privateEndpoints[key].id, '/'))}/default'
  properties: {
    privateDnsZoneConfigs: [{ name: 'blob', properties: { privateDnsZoneId: zone.id } }]
  }
}]

// existing A参照自体はZone Groupへの依存を作らないため、読取専用の
// 子配備を全Groupの完了後に開始します。自動管理AへのPUTは行いません。
module records 'audit-storage-private-dns-records.bicep' = {
  name: '${last(split(privateEndpoints.collectPlatform.id, '/'))}-dns-records'
  params: {
    privateDnsZoneId: zone.id
    auditStorage: auditStorage
    collectorKeys: collectorKeys
  }
  dependsOn: [zoneGroups]
}

output privateDnsZoneId string = zone.id
output privateDnsZoneGroupIds array = [for (key, index) in collectorKeys: zoneGroups[index].id]
output recordPrivateIps object = toObject(records.outputs.recordRows, row => row.key, row => row.addresses)
