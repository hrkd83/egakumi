// Zone Groupの完了後だけに実行する読取専用配備です。
// 自動管理されるAレコードへPUTせず、欠落時は後続DNSリンクを止めます。
targetScope = 'resourceGroup'

param privateDnsZoneId string
param auditStorage object
param collectorKeys string[] = ['collectPlatform', 'collectDocumentIntelligence']

resource zone 'Microsoft.Network/privateDnsZones@2024-06-01' existing = {
  name: last(split(privateDnsZoneId, '/'))
}

resource records 'Microsoft.Network/privateDnsZones/A@2024-06-01' existing = [for key in collectorKeys: {
  parent: zone
  name: auditStorage[key].name
}]

output recordRows array = [for (key, index) in collectorKeys: {
  key: key
  addresses: map(records[index].properties.aRecords, record => record.ipv4Address)
}]
