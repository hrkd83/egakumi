// 通知ジョブと、サービス RG 内にあるレジストリ・状態保管・監視対象への限定アクセス。
targetScope = 'resourceGroup'
import { repositoryReaderRole, repositoryReadCondition } from '../container-apps/registry-abac.bicep'

param stem string
param jobName string
param location string
param tags object
param profile string
param environmentId string
param registryServer string
param registryName string
param storageAccountName string
param monitoringGroupName string
param identity object
param metricRoleId string
param targets object
param live bool = false

@minLength(71)
@maxLength(71)
param imageDigest string

resource state 'Microsoft.Storage/storageAccounts@2025-01-01' existing = { name: storageAccountName }
resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = {
  parent: state
  name: 'default'
}
resource container 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobs
  name: 'notifications'
  properties: { publicAccess: 'None' }
}

// 試行は読取のみ。本監視では送信モジュールが用意した Blob 読取・書込・リース用ロールを再利用する。
var stateReaderRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')
var stateRoleId = live ? resourceId('Microsoft.Authorization/roleDefinitions', guid(resourceGroup().id, 'notification-outbox')) : stateReaderRoleId
resource stateGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: container
  name: guid(container.id, identity.principalId, stateRoleId)
  properties: {
    roleDefinitionId: stateRoleId
    principalId: identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource pull 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${stem}-notify-pull'
  location: location
  tags: tags
}
resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = { name: registryName }
resource pullGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: registry
  name: guid(registry.id, pull.id, repositoryReaderRole)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', repositoryReaderRole)
    conditionVersion: '2.0'
    condition: repositoryReadCondition(['notification-worker'])
    principalId: pull.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = {
  name: last(split(targets.apim, '/'))
}
resource apimMetrics 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (targets.apimPremium) {
  scope: apim
  name: guid(apim.id, identity.principalId, metricRoleId)
  properties: {
    roleDefinitionId: metricRoleId
    principalId: identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource job 'Microsoft.App/jobs@2025-07-01' = {
  name: jobName
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${pull.id}': {}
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
      registries: [{ server: registryServer, identity: pull.id }]
      identitySettings: [
        { identity: pull.id, lifecycle: 'None' }
        { identity: identity.id, lifecycle: 'Main' }
      ]
      scheduleTriggerConfig: { cronExpression: '*/5 * * * *', parallelism: 1, replicaCompletionCount: 1 }
    }
    template: {
      containers: [{
        name: 'notification-worker'
        image: '${registryServer}/notification-worker@${imageDigest}'
        resources: { cpu: json('0.25'), memory: '0.5Gi' }
        env: concat([
          { name: 'AZURE_CLIENT_ID', value: identity.clientId }
          { name: 'NOTIFICATION_STATE_URL', value: 'https://${state.name}.blob.${environment().suffixes.storage}/${container.name}/state.json' }
          { name: 'NOTIFICATION_WORKSPACE_ID', value: targets.workspace }
          { name: 'NOTIFICATION_SUBSCRIPTION_ID', value: subscription().subscriptionId }
          { name: 'NOTIFICATION_RESOURCE_GROUP', value: monitoringGroupName }
          { name: 'NOTIFICATION_STEM', value: stem }
          { name: 'NOTIFICATION_MODE', value: live ? 'monitor' : 'trial' }
          { name: 'NOTIFICATION_ENABLED', value: live ? 'true' : 'false' }
          { name: 'NOTIFICATION_PROFILE', value: profile }
          { name: 'NOTIFICATION_TARGETS', value: string(targets) }
        ], live ? [{
          name: 'NOTIFICATION_OUTBOX_URL'
          value: 'https://${state.name}.blob.${environment().suffixes.storage}/notification-outbox/queue.json'
        }] : [])
      }]
    }
  }
  dependsOn: [pullGrant, stateGrant, apimMetrics]
}
