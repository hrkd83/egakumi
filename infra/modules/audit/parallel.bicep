// Explicit, development-only deployment to the audit storage resource group.
// Keep the original Capture and indexer unchanged during parallel acceptance.
targetScope = 'resourceGroup'
import { auditIndexJobName } from './index-environment.bicep'

@description('payloadAuditBootstrap.plan from the current core deployment')
param plan object

@minLength(3)
@maxLength(24)
param storageAccountName string

@minLength(71)
@maxLength(71)
param indexDigest string

@description('Start of parallel processing, in YYYY-MM-DDTHH:mm:00Z UTC')
@minLength(20)
@maxLength(20)
param startUtc string

@description('Base64 encoding of a dedicated 32-byte history key')
@secure()
@minLength(44)
@maxLength(44)
param historyKey string

var group = resourceGroup()
var stem = '${group.tags['azd-env-name']}-${group.tags['azd-product']}'
var compact = replace(stem, '-', '')
var archiveConfig = loadJsonContent('../monitoring/audit-archive.json')
var expectedAccount = 'st${compact}${archiveConfig.collectors.collectPlatform.storageSuffix}'
var developmentHub = loadJsonContent('../../config/capacity/event-hubs.json').profiles.dev.auditEventHubs
var identityGroup = 'rg-${stem}-id'
var expectedIndexJobName = auditIndexJobName(stem)

resource auditNamespace 'Microsoft.EventHub/namespaces@2024-01-01' existing = {
  name: 'evhns-${stem}-audit'
}
resource indexer 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  scope: resourceGroup(identityGroup)
  name: 'id-${stem}-audit-index'
}
resource pull 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  scope: resourceGroup(identityGroup)
  name: 'id-${stem}-audit-pull'
}
resource indexEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' existing = {
  name: 'cae-${stem}-audit-index'
}

// Anchor identifiers in the target subscription and the monitor RG, not the input plan.
var validTarget = !contains([
  group.name =~ 'rg-${stem}-monitor'
  group.tags.module == 'monitor'
  environment().name == 'AzureCloud'
  plan.tags['azd-env-name'] == group.tags['azd-env-name']
  plan.tags['azd-product'] == group.tags['azd-product']
  plan.tags.module == 'svc'
  plan.indexTags['azd-env-name'] == group.tags['azd-env-name']
  plan.indexTags['azd-product'] == group.tags['azd-product']
  plan.indexTags.module == 'monitor'
  plan.location =~ group.location
  plan.capacity == loadJsonContent('../../config/capacity/audit-relay.json').profiles.dev.auditRelay
  plan.replayDays == developmentHub.retentionDays
  storageAccountName == expectedAccount
  plan.storageUrl == 'https://${expectedAccount}.blob.${environment().suffixes.storage}/'
  plan.indexEnvironmentId =~ indexEnvironment.id
  plan.indexEnvironmentName == indexEnvironment.name
  plan.indexer.id =~ indexer.id
  plan.pullIdentityId =~ pull.id
  plan.jobName == expectedIndexJobName
  plan.registryServer == 'cr${compact}app.azurecr.io'
  plan.eventHubNamespace == auditNamespace.name
  plan.eventHubName == 'payload-audit'
], false)
var validImage = startsWith(indexDigest, 'sha256:') && empty(filter(range(7, 64), i => !contains('0123456789abcdef', substring(indexDigest, i, 1))))
var validStart = endsWith(startUtc, ':00Z') && dateTimeFromEpoch(dateTimeToEpoch(startUtc)) == startUtc

// Every write uses this checked scope, including the Reader assignment on the existing archive.
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: validTarget && validImage && validStart ? storageAccountName : fail('Invalid audit plan, image digest or UTC start minute.')
}
resource blob 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}
resource archive 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' existing = {
  parent: blob
  name: 'gateway-audit-payload'
}
resource history 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blob
  name: 'gateway-audit-history'
  properties: {
    publicAccess: auditNamespace.sku.name == developmentHub.sku ? 'None' : fail('Only the development Event Hubs profile is supported.')
  }
}
// PUT creates an Unlocked policy. No irreversible lock action is performed.
resource retention 'Microsoft.Storage/storageAccounts/blobServices/containers/immutabilityPolicies@2023-05-01' = {
  parent: history
  name: 'default'
  properties: {
    immutabilityPeriodSinceCreationInDays: 22
    allowProtectedAppendWrites: false
  }
}

var principalId = (indexer.properties.principalId =~ plan.indexer.principalId && indexer.properties.clientId =~ plan.indexer.clientId)
  ? indexer.properties.principalId
  : fail('The audit index identity has changed.')
var blobContributorRole = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
var readerRole = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'acdd72a7-3385-48ef-bd42-f606fba81ae7')

resource historyWriter 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: history
  name: guid(history.id, plan.indexer.principalId, blobContributorRole)
  properties: { roleDefinitionId: blobContributorRole, principalId: principalId, principalType: 'ServicePrincipal' }
  dependsOn: [retention]
}
resource historyReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: history
  name: guid(history.id, plan.indexer.principalId, readerRole)
  properties: { roleDefinitionId: readerRole, principalId: principalId, principalType: 'ServicePrincipal' }
}
resource archiveReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: archive
  dependsOn: [retention]
  name: guid(archive.id, plan.indexer.principalId, readerRole)
  properties: { roleDefinitionId: readerRole, principalId: principalId, principalType: 'ServicePrincipal' }
}

// A distinct suffix keeps these executions out of the original indexer's prefix match.
var jobName = 'caj-${stem}-history'

resource parallel 'Microsoft.App/jobs@2025-07-01' = {
  name: jobName
  location: plan.location
  tags: group.tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${pull.id}': {}, '${indexer.id}': {} }
  }
  properties: {
    environmentId: indexEnvironment.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Manual'
      replicaTimeout: 290
      replicaRetryLimit: 0
      registries: [{ server: plan.registryServer, identity: pull.id }]
      identitySettings: [{ identity: pull.id, lifecycle: 'None' }, { identity: indexer.id, lifecycle: 'Main' }]
      secrets: [{ name: 'history-key', value: historyKey }]
      manualTriggerConfig: { parallelism: 1, replicaCompletionCount: 1 }
    }
    template: {
      containers: [{
        name: 'history'
        image: '${plan.registryServer}/gateway-audit-index@${indexDigest}'
        command: ['python', '-I', '-B', '/app/parallel_job.py']
        resources: { cpu: 1, memory: '2Gi' }
        env: [
          { name: 'AUDIT_STORAGE_ACCOUNT_URL', value: plan.storageUrl }
          { name: 'AUDIT_ARCHIVE_CONTAINER', value: archive.name }
          { name: 'AUDIT_INDEX_CONTAINER', value: 'gateway-audit-index' }
          { name: 'AUDIT_CHECKPOINT_CONTAINER', value: 'gateway-audit-state' }
          { name: 'AUDIT_CAPTURE_NAMESPACE', value: plan.eventHubNamespace }
          { name: 'AUDIT_EVENT_HUB_NAME', value: plan.eventHubName }
          { name: 'AUDIT_AZURE_CLIENT_ID', value: indexer.properties.clientId }
          { name: 'AUDIT_REPLAY_DAYS', value: string(plan.replayDays) }
          { name: 'AUDIT_HISTORY_CONTAINER', value: history.name }
          { name: 'AUDIT_STORAGE_ID', value: storage.id }
          { name: 'AUDIT_HISTORY_KEY', secretRef: 'history-key' }
          { name: 'AUDIT_RETENTION_DAYS', value: '21' }
          { name: 'AUDIT_START_UTC', value: startUtc }
        ]
      }]
    }
  }
  dependsOn: [historyWriter, historyReader, archiveReader]
}
