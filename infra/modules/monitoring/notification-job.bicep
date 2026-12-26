// 監視 RG に作る監視ジョブはサービス RG の証明書用 ACA 環境を使う。
targetScope = 'resourceGroup'

param stem string
param jobName string
param location string
param tags object
param profile string
param environmentId string
param registryServer string
param pullIdentityId string
param stateUrl string
param outboxUrl string
param monitoringGroupName string
param identity object
param targets object

@minLength(71)
@maxLength(71)
param imageDigest string

resource job 'Microsoft.App/jobs@2025-07-01' = {
  name: jobName
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${pullIdentityId}': {}
      '${identity.id}': {}
    }
  }
  properties: {
    environmentId: environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Schedule'
      replicaTimeout: 240
      replicaRetryLimit: 0
      registries: [{ server: registryServer, identity: pullIdentityId }]
      identitySettings: [
        { identity: pullIdentityId, lifecycle: 'None' }
        { identity: identity.id, lifecycle: 'Main' }
      ]
      scheduleTriggerConfig: { cronExpression: '*/5 * * * *', parallelism: 1, replicaCompletionCount: 1 }
    }
    template: {
      containers: [{
        name: 'notification-worker'
        image: '${registryServer}/notification-worker@${imageDigest}'
        resources: { cpu: json('0.25'), memory: '0.5Gi' }
        env: [
          { name: 'AZURE_CLIENT_ID', value: identity.clientId }
          { name: 'NOTIFICATION_STATE_URL', value: stateUrl }
          { name: 'NOTIFICATION_WORKSPACE_ID', value: targets.workspace }
          { name: 'NOTIFICATION_SUBSCRIPTION_ID', value: subscription().subscriptionId }
          { name: 'NOTIFICATION_RESOURCE_GROUP', value: monitoringGroupName }
          { name: 'NOTIFICATION_STEM', value: stem }
          { name: 'NOTIFICATION_MODE', value: 'monitor' }
          { name: 'NOTIFICATION_ENABLED', value: 'true' }
          { name: 'NOTIFICATION_PROFILE', value: profile }
          { name: 'NOTIFICATION_TARGETS', value: string(targets) }
          { name: 'NOTIFICATION_OUTBOX_URL', value: outboxUrl }
        ]
      }]
    }
  }
}
