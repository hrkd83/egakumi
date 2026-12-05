targetScope = 'resourceGroup'

param plan object
@minLength(71)
@maxLength(71)
param relayDigest string
@minLength(71)
@maxLength(71)
param indexDigest string

var commonIdentity = { '${plan.pullIdentityId}': {} }
var registry = { server: plan.registryServer, identity: plan.pullIdentityId }
var pullIdentitySettings = { identity: plan.pullIdentityId, lifecycle: 'None' }
var healthPath = '/__egakumi_audit_health'

resource environment 'Microsoft.App/managedEnvironments@2025-07-01' existing = {
  name: plan.environmentName
}

resource relay 'Microsoft.App/containerApps@2025-07-01' = {
  name: plan.appName
  location: plan.location
  tags: plan.tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: union(commonIdentity, { '${plan.relay.id}': {} })
  }
  properties: {
    environmentId: plan.environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      registries: [registry]
      identitySettings: [pullIdentitySettings, { identity: plan.relay.id, lifecycle: 'Main' }]
      ingress: {
        external: true
        targetPort: 8080
        transport: 'auto'
        allowInsecure: false
      }
    }
    template: {
      containers: [{
        name: 'relay'
        image: '${plan.registryServer}/gateway-audit-relay@${relayDigest}'
        resources: { cpu: plan.capacity.cpu, memory: plan.capacity.memory }
        env: [
          { name: 'APIM_GATEWAY_HOST', value: plan.apimGatewayHost }
          { name: 'AUDIT_EVENT_HUB_NAMESPACE', value: plan.eventHubHost }
          { name: 'AUDIT_EVENT_HUB_NAME', value: plan.eventHubName }
          { name: 'AUDIT_AZURE_CLIENT_ID', value: plan.relay.clientId }
        ]
        probes: [
          { type: 'Startup', httpGet: { path: healthPath, port: 8080 }, periodSeconds: 5, failureThreshold: 24 }
          { type: 'Readiness', httpGet: { path: healthPath, port: 8080 }, periodSeconds: 5, failureThreshold: 3 }
          { type: 'Liveness', tcpSocket: { port: 8080 }, periodSeconds: 15, failureThreshold: 3 }
        ]
      }]
      scale: {
        minReplicas: plan.capacity.minReplicas
        maxReplicas: plan.capacity.maxReplicas
        rules: [{ name: 'active-connections', http: { metadata: { concurrentRequests: '150' } } }]
      }
    }
  }
}

resource backendRoute 'Microsoft.App/managedEnvironments/httpRouteConfigs@2026-01-01' = {
  parent: environment
  name: plan.backendRouteName
  properties: {
    rules: [{
      routes: [{ match: { prefix: '/' } }]
      targets: [{ containerApp: relay.name }]
    }]
  }
}

resource indexer 'Microsoft.App/jobs@2025-07-01' = {
  name: plan.jobName
  location: plan.location
  tags: plan.tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: union(commonIdentity, { '${plan.indexer.id}': {} })
  }
  properties: {
    environmentId: plan.indexEnvironmentId
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Schedule'
      replicaTimeout: 290
      replicaRetryLimit: 0
      registries: [registry]
      identitySettings: [pullIdentitySettings, { identity: plan.indexer.id, lifecycle: 'Main' }]
      scheduleTriggerConfig: { cronExpression: '*/5 * * * *', parallelism: 1, replicaCompletionCount: 1 }
    }
    template: {
      containers: [{
        name: 'indexer'
        image: '${plan.registryServer}/gateway-audit-index@${indexDigest}'
        resources: { cpu: 1, memory: '2Gi' }
        env: [
          { name: 'AUDIT_STORAGE_ACCOUNT_URL', value: plan.storageUrl }
          { name: 'AUDIT_ARCHIVE_CONTAINER', value: 'gateway-audit-payload' }
          { name: 'AUDIT_INDEX_CONTAINER', value: 'gateway-audit-index' }
          { name: 'AUDIT_CHECKPOINT_CONTAINER', value: 'gateway-audit-state' }
          { name: 'AUDIT_CAPTURE_NAMESPACE', value: plan.eventHubNamespace }
          { name: 'AUDIT_EVENT_HUB_NAME', value: plan.eventHubName }
          { name: 'AUDIT_AZURE_CLIENT_ID', value: plan.indexer.clientId }
          { name: 'AUDIT_REPLAY_DAYS', value: string(plan.replayDays) }
        ]
      }]
    }
  }
}

output relayId string = relay.id
output indexJobId string = indexer.id
output backendRouteId string = backendRoute.id
output backendHost string = backendRoute.properties.fqdn
