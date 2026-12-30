// svc RG に単独で配備する。既存の基盤、鍵、イメージを参照し、APIM の切替は行わない。
targetScope = 'resourceGroup'

param stem string
@description('基盤が返した piiPlatform。未構築の環境では配備しない。')
param platform object
@description('APIM の専用サブネット。内部環境の NSG に加えて入口で制限する。')
param apimPrefix string
@minLength(71)
@maxLength(71)
param imageDigest string
@description('FLUX へのアクセスが必要な場合だけ有効にする。')
param grantCreativeModelsAccess bool = false
@allowed([1, 2, 3, 4])
param cpu int = 1
@minValue(1)
@maxValue(50)
param minReplicas int = 1
@minValue(1)
@maxValue(50)
param maxReplicas int = 2
@minValue(1)
@description('HTTP スケール判定の目標値。接続や検査の受付上限として使わない。')
param concurrentRequests int = 10

var tags = resourceGroup().tags ?? {}
var owned = resourceGroup().name == 'rg-${stem}-svc' && tags.?module == 'svc' && stem == '${tags['azd-env-name']}-${tags['azd-product']}'
var expectedEnvironmentName = 'cae-${stem}-pii'
var expectedAppName = 'ca-${stem}-pii'
var matchingPlatform = platform.environmentName == expectedEnvironmentName && platform.appName == expectedAppName && platform.environmentId =~ resourceId('Microsoft.App/managedEnvironments', expectedEnvironmentName) && platform.backendHost == '${expectedAppName}.${platform.defaultDomain}'
// ID・権限の配備を開始する前に、アプリの入力も検証する。
var validDigest = substring(imageDigest, 0, 7) == 'sha256:' && empty(filter(range(7, 64), index => !contains('0123456789abcdef', substring(imageDigest, index, 1))))
var targetStem = !owned || !matchingPlatform ? fail('PII platform or service group mismatch')
  : !validDigest ? fail('Expected a sha256 image digest')
  : maxReplicas < minReplicas ? fail('PII replica range mismatch')
  : stem

module identities 'identity.bicep' = {
  name: '${stem}-pii-identity'
  scope: resourceGroup('rg-${stem}-id')
  params: { stem: targetStem }
}

module access 'access.bicep' = {
  name: '${stem}-pii-access'
  params: {
    stem: targetStem
    runtimePrincipalId: identities.outputs.runtimeIdentity.principalId
    pullPrincipalId: identities.outputs.pullIdentity.principalId
    grantCreativeModelsAccess: grantCreativeModelsAccess
  }
}

// ACA 本体の identity キーには配備開始時点で確定している ID が必要。
var runtimeId = resourceId('rg-${stem}-id', 'Microsoft.ManagedIdentity/userAssignedIdentities', 'id-${stem}-pii')
var pullId = resourceId('rg-${stem}-id', 'Microsoft.ManagedIdentity/userAssignedIdentities', 'id-${stem}-pii-pull')
var environment = union(access.outputs.endpoints, { AZURE_CLIENT_ID: identities.outputs.runtimeIdentity.clientId })
var health = { path: '/healthz', port: 8080, scheme: 'HTTP' }

resource relay 'Microsoft.App/containerApps@2025-07-01' = {
  name: expectedAppName
  location: resourceGroup().location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${runtimeId}': {}, '${pullId}': {} }
  }
  properties: {
    environmentId: platform.environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 8080
        transport: 'auto'
        ipSecurityRestrictions: [
          { name: 'apim', action: 'Allow', ipAddressRange: apimPrefix }
        ]
      }
      registries: [{ server: access.outputs.registryServer, identity: pullId }]
      identitySettings: [
        { identity: runtimeId, lifecycle: 'Main' }
        { identity: pullId, lifecycle: 'None' }
      ]
      secrets: [
        { name: 'pii-ingress-key', keyVaultUrl: access.outputs.ingressSecretUri, identity: runtimeId }
        { name: 'pii-receipt-key', keyVaultUrl: access.outputs.receiptSecretUri, identity: runtimeId }
      ]
    }
    template: {
      containers: [{
        name: 'pii-relay'
        image: '${access.outputs.registryServer}/pii-relay@${imageDigest}'
        resources: { cpu: cpu, memory: '${cpu * 2}Gi' }
        env: concat(map(items(environment), item => { name: item.key, value: item.value }), [
          { name: 'PII_INGRESS_KEY', secretRef: 'pii-ingress-key' }
          { name: 'PII_RECEIPT_KEY', secretRef: 'pii-receipt-key' }
        ])
        probes: [
          { type: 'Startup', httpGet: health, periodSeconds: 5, failureThreshold: 24 }
          { type: 'Readiness', httpGet: health, periodSeconds: 5, failureThreshold: 3 }
          { type: 'Liveness', httpGet: health, periodSeconds: 15, failureThreshold: 3 }
        ]
      }]
      scale: {
        minReplicas: minReplicas
        maxReplicas: maxReplicas
        rules: [
          { name: 'requests', http: { metadata: { concurrentRequests: string(concurrentRequests) } } }
          { name: 'cpu', custom: { type: 'cpu', metadata: { type: 'Utilization', value: '70' } } }
          { name: 'memory', custom: { type: 'memory', metadata: { type: 'Utilization', value: '75' } } }
        ]
      }
    }
  }
}

output applicationId string = relay.id
output backendHost string = relay.properties.configuration.ingress.fqdn
output ingressSecretUri string = access.outputs.ingressSecretUri
