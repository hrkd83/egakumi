// Provisioning creates the private environment and its dependencies first. Apply this
// template only after a digest was pushed and the temporary writer was removed.
targetScope = 'resourceGroup'
param jobPlan object
@secure()
param accountEmail string
@minLength(71)
@maxLength(71)
param imageDigest string
param storageAudience string

var image = '${jobPlan.registryServer}/certificate-jobs@${imageDigest}'
var tlsInterval = jobPlan.tlsConfig.renewIntervalHours
var cron = tlsInterval == 24 ? '0 0 * * *' : (24 % tlsInterval == 0 ? '0 */${tlsInterval} * * *' : '0 * * * *')

resource tlsJob 'Microsoft.App/jobs@2025-07-01' = {
  name: jobPlan.jobName
  location: jobPlan.location
  tags: jobPlan.tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${jobPlan.pullIdentityId}': {}
      '${jobPlan.tlsIdentity.id}': {}
      '${jobPlan.dnsIdentityId}': {}
    }
  }
  properties: {
    environmentId: jobPlan.environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Schedule'
      replicaTimeout: 3300
      replicaRetryLimit: 0
      registries: [{ server: jobPlan.registryServer, identity: jobPlan.pullIdentityId }]
      identitySettings: [
        { identity: jobPlan.pullIdentityId, lifecycle: 'None' }
        { identity: jobPlan.tlsIdentity.id, lifecycle: 'Main' }
        { identity: jobPlan.dnsIdentityId, lifecycle: 'Main' }
      ]
      secrets: [{ name: 'acme-account-contact', value: accountEmail }]
      scheduleTriggerConfig: { cronExpression: cron, parallelism: 1, replicaCompletionCount: 1 }
    }
    template: {
      containers: [{
        name: 'certificate-worker'
        image: image
        resources: { cpu: 1, memory: '2Gi' }
        env: [
          { name: 'CERTIFICATE_MODE', value: 'tls' }
          { name: 'CERTIFICATE_ACTION', value: 'renew' }
          { name: 'CERTIFICATE_CONFIG_JSON', value: string(jobPlan.tlsConfig) }
          { name: 'CERTIFICATE_CLIENT_ID', value: jobPlan.tlsIdentity.clientId }
          { name: 'CERTIFICATE_DNS_CLIENT_ID', value: jobPlan.dnsClientId }
          { name: 'CERTIFICATE_STORAGE_URL', value: jobPlan.storageUrl }
          { name: 'CERTIFICATE_STORAGE_AUDIENCE', value: storageAudience }
          { name: 'CERTIFICATE_RECEIPT_CONTAINER', value: jobPlan.receiptContainerName }
          { name: 'CERTIFICATE_ACCOUNT_EMAIL', secretRef: 'acme-account-contact' }
        ]
      }]
    }
  }
}

output tlsJobId string = tlsJob.id
