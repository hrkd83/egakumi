targetScope = 'resourceGroup'

param plan object
@minLength(71)
@maxLength(71)
param indexDigest string

var commonIdentity = { '${plan.pullIdentityId}': {} }
var registry = { server: plan.registryServer, identity: plan.pullIdentityId }
var pullIdentitySettings = { identity: plan.pullIdentityId, lifecycle: 'None' }

resource indexer 'Microsoft.App/jobs@2025-07-01' = {
  name: plan.jobName
  location: plan.location
  tags: plan.indexTags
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

output indexJobId string = indexer.id
