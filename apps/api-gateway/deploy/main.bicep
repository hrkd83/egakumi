// GatewayのAPI設定・Credential Manager子接続・SQLジョブ・Brokerを配備する入口です。
// APIM、SQLサーバーと接続台帳DB、専用ID、ネットワーク、ACRとBroker用CAEはCoreで準備します。
targetScope = 'resourceGroup'
param configuration object
param foundation object
@secure()
@description('初回だけ生成する内部通信の共有鍵。空の場合は既存の鍵を保持します。')
param brokerKey string = ''
@description('Graph OBO用のEntraアプリとフェデレーション用マネージドID。')
param graphObo object = {}
param credentialOidcIdentity object = {}
param imageDigest string = ''
@description('Container Apps に渡す CPU 数の JSON 表記。ARM の string() は小数を変換できません。')
param brokerCpu string
param responsesCatalog string
param responsesWebSocketEnabled bool = false
@description('SQL初期化成功後の2回目の配備でBroker本体・定期照合・APIM設定を反映します。')
param deployApplication bool = false

var stem = configuration.resourceStem
var location = configuration.location
var profiles = configuration.credentialProfiles
var login = configuration.gateway.authentication.?credentialLogin ?? { providerNames: [] }
var session = configuration.credentialBrokerSession
var brokerUrl = 'https://${broker.outputs.applicationName}.${broker.outputs.environmentDomain}'

module access '../../credential-broker/deploy/broker-access.bicep' = {
  name: '${stem}-gateway-access'
  params: {
    apimVaultName: foundation.apimVaultName
    registryName: foundation.registryName
    runtimeIdentity: foundation.runtimeIdentity
    schemaIdentity: foundation.schemaIdentity
    reconcileIdentity: foundation.reconcileIdentity
    brokerKey: brokerKey
  }
}

// 同じAPIMへのCM更新は直列にし、既存の本人接続は削除・再作成しません。
@batchSize(1)
module providers 'credential-manager.bicep' = [for provider in configuration.credentialPhysicalProviders: {
  name: 'cm-provider-${uniqueString(stem, provider.name)}'
  params: {
    apimName: foundation.apimName
    apimPrincipalId: foundation.apimPrincipalId
    providerName: provider.name
    tenantId: configuration.tenantId
    connectionNames: provider.connectionNames
  }
}]
module brokerAccess 'credential-access.bicep' = [for provider in configuration.credentialPhysicalProviders: if (contains(login.providerNames, provider.sourceName)) {
  name: 'cm-broker-${uniqueString(stem, provider.name)}'
  params: {
    apimName: foundation.apimName
    providerName: provider.name
    brokerPrincipalId: foundation.runtimeIdentity.principalId
    reconcilePrincipalId: foundation.reconcileIdentity.principalId
    roleIds: foundation.credentialManagerRoleIds
  }
  dependsOn: [providers]
}]

module broker '../../credential-broker/deploy/broker.bicep' = {
  name: '${stem}-gateway-broker'
  params: {
    stem: stem
    location: location
    registryName: foundation.registryName
    imageDigest: imageDigest
    runtimeIdentity: foundation.runtimeIdentity
    schemaIdentity: foundation.schemaIdentity
    reconcileIdentity: foundation.reconcileIdentity
    sqlServer: foundation.sqlServer
    database: foundation.databaseName
    profiles: profiles
    publicOrigin: 'https://${configuration.gateway.publicHostName}'
    apimPrincipalId: foundation.apimPrincipalId
    apimName: foundation.apimName
    brokerKeySecretUri: access.outputs.keySecretUri
    piiMasking: foundation.piiMasking
    credentialOidcIdentity: credentialOidcIdentity
    graphObo: graphObo
    idleTimeoutSeconds: session.idleTimeoutSeconds
    absoluteLifetimeSeconds: session.absoluteLifetimeSeconds
    rotationIntervalSeconds: session.rotationIntervalSeconds
    rotationGraceSeconds: session.rotationGraceSeconds
    rotationHandoffSeconds: session.rotationHandoffSeconds
    rotationCandidateTtlSeconds: session.rotationCandidateTtlSeconds
    transactionLifetimeSeconds: session.transactionLifetimeSeconds
    loginCallsPerMinute: session.loginCallsPerMinute
    minReplicas: configuration.credentialBroker.minReplicas
    maxReplicas: configuration.credentialBroker.maxReplicas
    cpu: brokerCpu
    responsesCatalog: responsesCatalog
    responsesWebSocketEnabled: responsesWebSocketEnabled
    memory: configuration.credentialBroker.?memory ?? '1Gi'
    deployApplication: deployApplication
  }
  dependsOn: [brokerAccess]
}
module settings 'apim-settings.bicep' = if (deployApplication) {
  name: '${stem}-gateway-apim-settings'
  params: {
    names: { apim: foundation.apimName }
    authentication: configuration.gateway.authentication
    tenantId: configuration.tenantId
    l7IngressSecretIdentifier: foundation.l7IngressSecretIdentifier
    realtimeTicketSecretIdentifier: foundation.realtimeTicketSecretIdentifier
    credentialBrokerUrl: brokerUrl
    credentialBrokerSecretIdentifier: access.outputs.keySecretUri
  }
  dependsOn: [broker]
}

output migrationJob string = broker.outputs.migrationJob
output applicationName string = broker.outputs.applicationName
output databaseId string = foundation.databaseId
output managementMaintenance object = {
  sqlDatabaseIds: [foundation.databaseId]
  applicationIds: broker.outputs.applicationIds
  jobIds: broker.outputs.jobIds
  environmentIds: [broker.outputs.environmentId]
}
output credentialBroker object = {
  applicationName: broker.outputs.applicationName
  apimPrincipalId: foundation.apimPrincipalId
  resourceGroup: resourceGroup().name
  url: brokerUrl
  environmentName: broker.outputs.environmentName
  environmentId: broker.outputs.environmentId
  registryName: foundation.registryName
  sqlServer: foundation.sqlServer
  database: foundation.databaseName
  databaseId: foundation.databaseId
  runtimeIdentity: foundation.runtimeIdentity
  schemaIdentity: foundation.schemaIdentity
  reconcileIdentity: foundation.reconcileIdentity
  brokerKeySecretUri: access.outputs.keySecretUri
  credentialOidcIdentity: credentialOidcIdentity
  privateEndpointId: foundation.sqlPrivateEndpointId
}
