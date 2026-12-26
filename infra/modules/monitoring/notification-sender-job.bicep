// 専用の内部 ACA 環境から、通知専用 Blob に登録された通知だけを配送する。
targetScope = 'resourceGroup'

param stem string
param location string
param tags object
param profile string
param portalResources object
param queueUrl string
param registryServer string
param senderSubnetId string
param workspaceId string
param senderIdentity object
param pullIdentityId string
param acsHost string
param domainName string
param senderUsername string
@secure()
param recipientsJson string
@minLength(71)
@maxLength(71)
param imageDigest string

var hex = ['0', '1', '2', '3', '4', '5', '6', '7', '8', '9', 'a', 'b', 'c', 'd', 'e', 'f']
var invalidDigestCharacters = reduce(hex, substring(imageDigest, 7), (rest, digit) => replace(rest, digit, ''))
var digest = startsWith(imageDigest, 'sha256:') && empty(invalidDigestCharacters) ? imageDigest : fail('Pin the reviewed notification image.')

resource senderEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' = {
  name: 'cae-${stem}-mail'
  location: location
  tags: tags
  properties: {
    publicNetworkAccess: 'Disabled'
    vnetConfiguration: { infrastructureSubnetId: senderSubnetId, internal: true }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
    peerTrafficConfiguration: { encryption: { enabled: true } }
    appLogsConfiguration: { destination: 'azure-monitor' }
  }
}

resource logs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'notification-sender'
  scope: senderEnvironment
  properties: {
    workspaceId: workspaceId
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      { category: 'ContainerAppConsoleLogs', enabled: true }
      { category: 'ContainerAppSystemLogs', enabled: true }
    ]
  }
}

// 監視・送信・死活確認は各5分間隔で、開始時刻を1分ずつずらす。
var jobs = [
  { name: 'mail', container: 'notification-sender', mode: 'send', cron: '1-59/5 * * * *' }
  { name: 'watch', container: 'notification-watch', mode: 'watch', cron: '2-59/5 * * * *' }
]

resource senderJob 'Microsoft.App/jobs@2025-07-01' = [for job in jobs: {
  name: 'caj-${stem}-${job.name}'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${pullIdentityId}': {}
      '${senderIdentity.id}': {}
    }
  }
  properties: {
    environmentId: senderEnvironment.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Schedule'
      scheduleTriggerConfig: { cronExpression: job.cron, parallelism: 1, replicaCompletionCount: 1 }
      replicaTimeout: 240
      replicaRetryLimit: 0
      registries: [{ server: registryServer, identity: pullIdentityId }]
      identitySettings: [
        { identity: pullIdentityId, lifecycle: 'None' }
        { identity: senderIdentity.id, lifecycle: 'Main' }
      ]
      secrets: [{ name: 'recipients', value: recipientsJson }]
    }
    template: {
      containers: [{
        name: job.container
        image: '${registryServer}/notification-worker@${digest}'
        resources: { cpu: json('0.25'), memory: '0.5Gi' }
        env: [
          { name: 'AZURE_CLIENT_ID', value: senderIdentity.clientId }
          { name: 'NOTIFICATION_MODE', value: job.mode }
          { name: 'NOTIFICATION_ENABLED', value: 'true' }
          { name: 'NOTIFICATION_PROFILE', value: profile }
          { name: 'NOTIFICATION_PRODUCT_NAME', value: tags['azd-product'] }
          { name: 'NOTIFICATION_ENVIRONMENT_NAME', value: tags['azd-env-name'] }
          { name: 'NOTIFICATION_PORTAL_RESOURCES', value: string(portalResources) }
          { name: 'NOTIFICATION_OUTBOX_URL', value: queueUrl }
          { name: 'NOTIFICATION_ACS_HOST', value: acsHost }
          { name: 'NOTIFICATION_DOMAIN', value: domainName }
          { name: 'NOTIFICATION_SENDER_USERNAME', value: senderUsername }
          { name: 'NOTIFICATION_RECIPIENTS', secretRef: 'recipients' }
        ]
      }]
    }
  }
  dependsOn: [logs]
}]

output environmentId string = senderEnvironment.id
output jobId string = senderJob[0].id
output jobNames array = [for (job, i) in jobs: senderJob[i].name]
