// PII アプリの配備後、通常の REST 切替・監査中継での受付開始より前に svc へ配備する。
targetScope = 'resourceGroup'

param stem string
@minLength(6)
@maxLength(6)
param apimInstanceId string
@description('既存の共通認証設定と Responses API の公開範囲に合わせる。')
param entraEnabled bool
param released bool
param provisionResponsesSocket bool = false

var tags = resourceGroup().tags ?? {}
var owned = resourceGroup().name == 'rg-${stem}-svc' && tags.?module == 'svc' && stem == '${tags['azd-env-name']}-${tags['azd-product']}'
var target = owned ? stem : fail('Invalid service group for PII routing')
resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = {
  name: 'apim-${target}-${apimInstanceId}'
}
resource vault 'Microsoft.KeyVault/vaults@2024-11-01' existing = { name: 'kv-${target}-api' }
resource environment 'Microsoft.App/managedEnvironments@2025-07-01' existing = { name: 'cae-${target}-pii' }
resource relay 'Microsoft.App/containerApps@2025-07-01' existing = { name: 'ca-${target}-pii' }
var props = relay.properties
var hostname = '${relay.name}.${environment.properties.defaultDomain}'
var appEnvironmentId = props.?environmentId ?? ''
var legacyEnvironmentId = props.?managedEnvironmentId ?? ''
var environmentSet = !empty(appEnvironmentId) || !empty(legacyEnvironmentId)
var validEnvironment = environmentSet && (empty(appEnvironmentId) || appEnvironmentId =~ environment.id) && (empty(legacyEnvironmentId) || legacyEnvironmentId =~ environment.id)
var validHost = environment.properties.vnetConfiguration.internal == true && environment.properties.publicNetworkAccess == 'Disabled' && validEnvironment && props.configuration.ingress.fqdn == hostname && !empty(props.latestReadyRevisionName) && props.latestRevisionName == props.latestReadyRevisionName
resource backend 'Microsoft.ApiManagement/service/backends@2024-05-01' = {
  parent: apim
  name: 'core-pii-relay'
  properties: {
    protocol: 'http'
    url: validHost ? 'https://${hostname}' : fail('Check the private PII relay and ready revision')
    tls: { validateCertificateChain: true, validateCertificateName: true }
  }
}
resource key 'Microsoft.ApiManagement/service/namedValues@2024-05-01' = {
  parent: apim
  name: 'core-pii-ingress-key'
  properties: {
    displayName: 'core-pii-ingress-key'
    secret: true
    keyVault: {
      secretIdentifier: validHost ? '${vault.properties.vaultUri}secrets/core-pii-ingress-key' : fail('Check the private PII relay and ready revision')
    }
  }
}

module socket '../responses-internal/main.bicep' = if (provisionResponsesSocket) {
  name: 'apim-responses-socket'
  dependsOn: [key, backend]
  params: {
    apimName: apim.name
    backendHost: validHost ? hostname : fail('Check the private PII relay and ready revision')
    entraEnabled: entraEnabled
    released: released
  }
}
