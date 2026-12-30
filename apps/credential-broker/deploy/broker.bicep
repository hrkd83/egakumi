// 検証済みの同一イメージを、SQL初期化ジョブ・認証窓口・定期照合に使います。
targetScope = 'resourceGroup'
param stem string
param location string = resourceGroup().location
param registryName string
param imageDigest string
param runtimeIdentity object
param schemaIdentity object
param reconcileIdentity object
param sqlServer string
param database string
param profiles object
param responsesCatalog string
param responsesWebSocketEnabled bool = false
param publicOrigin string
param apimPrincipalId string
param apimName string
param brokerKeySecretUri string
param credentialOidcIdentity object = {}
param piiMasking object
param graphObo object = {}
param idleTimeoutSeconds int
param absoluteLifetimeSeconds int
param rotationIntervalSeconds int
param rotationGraceSeconds int
param rotationHandoffSeconds int
param rotationCandidateTtlSeconds int
param transactionLifetimeSeconds int
param loginCallsPerMinute int = 10
param minReplicas int = 2
param maxReplicas int = 4
param cpu string = '0.5'
@allowed(['1Gi', '2Gi', '4Gi'])
param memory string = '1Gi'
param deployApplication bool = false
@allowed(['migrate', 'observe-schema'])
param schemaAction string = 'migrate'
var tags = resourceGroup().tags ?? {}

resource environment 'Microsoft.App/managedEnvironments@2025-01-01' existing = { name: 'cae-${stem}-broker' }
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }
var image = '${registry.properties.loginServer}/credential-broker@${imageDigest}'
var commonEnvironment = {
  AZURE_SQL_SERVER: sqlServer
  AZURE_SQL_DATABASE: database
  AZURE_SUBSCRIPTION_ID: subscription().subscriptionId
  AZURE_RESOURCE_GROUP: resourceGroup().name
  AZURE_TENANT_ID: tenant().tenantId
  APIM_NAME: apimName
  APIM_PRINCIPAL_ID: apimPrincipalId
  BROKER_PUBLIC_ORIGIN: publicOrigin
  BROKER_PROFILES_JSON: string(profiles)
  BROKER_IDLE_TIMEOUT_SECONDS: string(idleTimeoutSeconds)
  BROKER_ABSOLUTE_LIFETIME_SECONDS: string(absoluteLifetimeSeconds)
  BROKER_ROTATION_INTERVAL_SECONDS: string(rotationIntervalSeconds)
  BROKER_ROTATION_GRACE_SECONDS: string(rotationGraceSeconds)
  BROKER_ROTATION_HANDOFF_SECONDS: string(rotationHandoffSeconds)
  BROKER_ROTATION_CANDIDATE_TTL_SECONDS: string(rotationCandidateTtlSeconds)
  BROKER_TRANSACTION_TTL_SECONDS: string(transactionLifetimeSeconds)
  BROKER_LOGIN_CALLS_PER_MINUTE: string(loginCallsPerMinute)
}
var runtimeEnvironment = union(
  commonEnvironment,
  { AZURE_CLIENT_ID: runtimeIdentity.clientId },
  { FOUNDRY_RESPONSES_CATALOG: responsesCatalog },
  responsesWebSocketEnabled ? { RESPONSES_WEBSOCKET_ENABLED: 'true' } : {}
)
var piiEnvironment = {
  PII_COSMOS_ENDPOINT: piiMasking.cosmosEndpoint
  PII_COSMOS_DATABASE: piiMasking.database
  PII_COSMOS_CONTAINER: piiMasking.container
  PII_LANGUAGE_ENDPOINT: piiMasking.languageEndpoint
}
var schemaEnvironment = {
  AZURE_SQL_SERVER: sqlServer
  AZURE_SQL_DATABASE: database
  BROKER_PROFILES_JSON: string(profiles)
  AZURE_CLIENT_ID: schemaIdentity.clientId
  SQL_RUNTIME_CLIENT_ID: runtimeIdentity.clientId
  SQL_RUNTIME_USER_NAME: runtimeIdentity.name
  SQL_RECONCILE_CLIENT_ID: reconcileIdentity.clientId
  SQL_RECONCILE_USER_NAME: reconcileIdentity.name
}
var reconcileEnvironment = [
  { name: 'AZURE_SQL_SERVER', value: sqlServer }
  { name: 'AZURE_SQL_DATABASE', value: database }
  { name: 'AZURE_CLIENT_ID', value: reconcileIdentity.clientId }
  { name: 'AZURE_SUBSCRIPTION_ID', value: subscription().subscriptionId }
  { name: 'AZURE_RESOURCE_GROUP', value: resourceGroup().name }
  { name: 'APIM_NAME', value: apimName }
  { name: 'BROKER_PROFILES_JSON', value: string(profiles) }
]
var oidcEnvironment = empty(credentialOidcIdentity) ? {} : {
  BROKER_OIDC_MANAGED_IDENTITY_CLIENT_ID: credentialOidcIdentity.clientId
}
var oboEnvironment = empty(graphObo) ? {} : {
  BROKER_OBO_TENANT_ID: graphObo.tenantId
  BROKER_OBO_CLIENT_ID: graphObo.clientId
  BROKER_OBO_MANAGED_IDENTITY_CLIENT_ID: graphObo.managedIdentityClientId
}
var runtimeIdentities = union({ '${runtimeIdentity.id}': {} }, empty(graphObo) ? {} : {
  '${graphObo.managedIdentityResourceId}': {}
}, empty(credentialOidcIdentity) ? {} : {
  '${credentialOidcIdentity.id}': {}
})
resource migration 'Microsoft.App/jobs@2025-01-01' = {
  name: 'caj-${stem}-schema'
  location: location
  tags: tags
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${schemaIdentity.id}': {} } }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Manual'
      replicaTimeout: 600
      replicaRetryLimit: 0
      manualTriggerConfig: { replicaCompletionCount: 1, parallelism: 1 }
      registries: [{ server: registry.properties.loginServer, identity: schemaIdentity.id }]
    }
    template: { containers: [{
      name: 'schema'
      image: image
      command: ['python', '-m', 'credential_broker.cli']
      args: [schemaAction]
      env: [for item in items(schemaEnvironment): { name: item.key, value: item.value }]
      resources: { cpu: json('0.5'), memory: '1Gi' }
    }] }
  }
}
resource app 'Microsoft.App/containerApps@2025-01-01' = if (deployApplication) {
  name: 'ca-${stem}-credentials'
  location: location
  tags: tags
  identity: { type: 'UserAssigned', userAssignedIdentities: runtimeIdentities }
  properties: {
    managedEnvironmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      // 専用の内部CAEのILBから、別サブネットにいるAPIMだけがHTTPSで接続します。
      ingress: { external: true, targetPort: 8000, transport: 'http', allowInsecure: false }
      registries: [{ server: registry.properties.loginServer, identity: runtimeIdentity.id }]
      secrets: [{ name: 'broker-key', keyVaultUrl: brokerKeySecretUri, identity: runtimeIdentity.id }]
    }
    template: {
      containers: [{
        name: 'credential-broker'
        image: image
        env: concat(map(items(union(runtimeEnvironment, oboEnvironment, oidcEnvironment, piiEnvironment)), item => { name: item.key, value: item.value }), [{ name: 'BROKER_SHARED_KEY', secretRef: 'broker-key' }])
        resources: { cpu: json(cpu), memory: memory }
        probes: [for type in ['Startup', 'Readiness', 'Liveness']: {
          type: type
          httpGet: { path: type == 'Startup' ? '/health/pii-masking-v2' : '/health/gateway-caller-v1', port: 8000, scheme: 'HTTP' }
          initialDelaySeconds: 10
          periodSeconds: 15
          failureThreshold: 20
        }]
      }]
      scale: { minReplicas: minReplicas, maxReplicas: maxReplicas }
    }
  }
}
// 毎時の照合に、60日未使用・解除待ち接続の限定回収を含めます。
// SQLの確保・CMのETag/削除完了・同じ確保状態を確認後にだけ容量を解放します。
resource reconciliation 'Microsoft.App/jobs@2025-01-01' = if (deployApplication) {
  name: 'caj-${stem}-recon'
  location: location
  tags: tags
  identity: { type: 'UserAssigned', userAssignedIdentities: { '${reconcileIdentity.id}': {} } }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Schedule'
      replicaTimeout: 1800
      replicaRetryLimit: 0
      scheduleTriggerConfig: { cronExpression: '17 * * * *', replicaCompletionCount: 1, parallelism: 1 }
      registries: [{ server: registry.properties.loginServer, identity: reconcileIdentity.id }]
    }
    template: { containers: [{
      name: 'reconcile'
      image: image
      command: ['python', '-m', 'credential_broker.cli']
      args: ['reconcile', '--execute']
      env: reconcileEnvironment
      resources: { cpu: json('0.5'), memory: '1Gi' }
    }] }
  }
}
output migrationJob string = migration.name
output applicationName string = 'ca-${stem}-credentials'
// 管理VMの保守割当は、各段階で実際に作成した資源だけを対象にします。
output applicationIds array = deployApplication ? [app!.id] : []
output jobIds array = deployApplication ? [migration.id, reconciliation!.id] : [migration.id]
output environmentName string = environment.name
output environmentId string = environment.id
output environmentDomain string = environment.properties.defaultDomain
