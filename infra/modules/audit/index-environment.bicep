targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param subnetId string
param diagnosticSettingProperties object

@export()
func auditIndexJobName(resourceStem string) string => length('caj-${resourceStem}-audit-index') > 31 ? 'caj-${resourceStem}-index' : 'caj-${resourceStem}-audit-index'

resource indexEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-${stem}-audit-index'
  location: location
  tags: tags
  properties: {
    vnetConfiguration: { infrastructureSubnetId: subnetId, internal: true }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    peerTrafficConfiguration: { encryption: { enabled: true } }
    publicNetworkAccess: 'Disabled'
    appLogsConfiguration: { destination: 'azure-monitor' }
  }
}

resource indexLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'gateway-audit'
  scope: indexEnvironment
  properties: diagnosticSettingProperties
}

output plan object = {
  indexEnvironmentId: indexEnvironment.id
  indexEnvironmentName: indexEnvironment.name
  jobName: auditIndexJobName(stem)
  indexTags: tags
}
