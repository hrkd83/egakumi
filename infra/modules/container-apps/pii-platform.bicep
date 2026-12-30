// 認証後のPII中継専用。APIMのバックエンド切替はアプリ配備後の別工程で行います。
targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param subnetId string
param diagnosticSettingProperties object

resource piiEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-${stem}-pii'
  location: location
  tags: tags
  properties: {
    vnetConfiguration: { infrastructureSubnetId: subnetId, internal: true }
    publicNetworkAccess: 'Disabled'
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    peerTrafficConfiguration: { encryption: { enabled: true } }
    appLogsConfiguration: { destination: 'azure-monitor' }
  }
}

resource logs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: piiEnvironment
  name: 'pii-logs'
  properties: diagnosticSettingProperties
}

var appName = 'ca-${stem}-pii'
output platform object = {
  environmentName: piiEnvironment.name
  environmentId: piiEnvironment.id
  infrastructureSubnetId: subnetId
  privateIp: piiEnvironment.properties.staticIp
  defaultDomain: piiEnvironment.properties.defaultDomain
  appName: appName
  backendHost: '${appName}.${piiEnvironment.properties.defaultDomain}'
}
