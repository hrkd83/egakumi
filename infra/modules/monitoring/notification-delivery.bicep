targetScope = 'resourceGroup'

param stem string
param tags object

@secure()
param contact object

var contacts = empty(contact.operatorEmailAddresses) ? fail('A notification recipient is required.') : contact.operatorEmailAddresses

// この通知は監視ジョブの成否に依存しない標準メールで送る。
resource emergency 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: 'ag-${stem}-notification-health'
  location: 'global'
  tags: tags
  properties: {
    enabled: true
    groupShortName: 'notifyHealth'
    emailReceivers: [for (address, i) in contacts: {
      name: 'operator-${i}'
      emailAddress: address
      useCommonAlertSchema: true
    }]
  }
}
