targetScope = 'resourceGroup'

param location string
@minLength(3)
@maxLength(17)
param resourceStem string
param ownershipTags object
param idResourceGroup string
param certificateRegistryId string
param certificateStorageAccountId string
param logAnalyticsResourceId string
param imagePullIdentityId string
@allowed(['bootstrap', 'runtime'])
param phase string
@description('The approved worker image using the private registry and an immutable digest.')
param workerImage string
@secure()
param caTrust object
param bootstrapNonce string = ''
param firewallPolicyResourceId string = ''
param firewallResourceId string = ''
param appGatewayResourceId string = ''
param probeTarget object = {}
param rehearsal object = {}
param rootRotationEnabled bool = false
param gatewayWafPolicyNames string[] = []
param operationsActionGroupResourceId string = ''
param notificationLive bool = false

var isBootstrap = phase == 'bootstrap'
var rotateRoot = !isBootstrap && rootRotationEnabled
var stateContainerName = 'firewall-ca'
var bootstrapIdentityName = 'id-${resourceStem}-ca-bootstrap'

// ACA Job names must be shorter than 32 characters. Keep the full stem.
func caJobName(stem string, kind string) string => length('caj-${stem}-ca-${kind}') <= 31 ? 'caj-${stem}-ca-${kind}' : 'caj-${stem}-${kind}'

resource stateStorage 'Microsoft.Storage/storageAccounts@2025-01-01' existing = {
  name: last(split(certificateStorageAccountId, '/'))
}
resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' existing = {
  parent: stateStorage
  name: 'default'
}
resource stateContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' existing = {
  parent: blobService
  name: stateContainerName
}
resource requestContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' existing = {
  parent: blobService
  name: 'renew-requests'
}
resource registry 'Microsoft.ContainerRegistry/registries@2025-04-01' existing = {
  name: last(split(certificateRegistryId, '/'))
}
resource environment 'Microsoft.App/managedEnvironments@2025-07-01' existing = {
  name: 'cae-${resourceStem}-firewall-ca'
}
resource rootVault 'Microsoft.KeyVault/vaults@2026-02-01' existing = { name: 'kv-${resourceStem}-rca' }
resource rootKey 'Microsoft.KeyVault/vaults/keys@2026-02-01' existing = {
  parent: rootVault
  name: 'firewall-inspection-root-ca'
}
resource certificateVault 'Microsoft.KeyVault/vaults@2026-02-01' existing = { name: 'kv-${resourceStem}-ica' }
// The bootstrap hook precreates this record. Its resource symbol provides the exact assignment scope.
#disable-next-line no-deployments-resources
resource initialReceipt 'Microsoft.Resources/deployments@2022-09-01' existing = {
  name: 'firewall-ca-initial-reference'
}

var workerKinds = ['scheduler', 'issuer', 'applier']
resource workers 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = [for kind in workerKinds: {
  name: 'id-${resourceStem}-ca-${kind}'
  scope: resourceGroup(idResourceGroup)
}]
resource bootstrapIdentityResource 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: bootstrapIdentityName
  scope: resourceGroup(idResourceGroup)
}
module bootstrapIdentityDeployment './identities.bicep' = if (isBootstrap) {
  name: '${resourceStem}-firewall-ca-bootstrap-identity'
  scope: resourceGroup(idResourceGroup)
  params: {
    location: location
    ownershipTags: ownershipTags
    identityNames: [bootstrapIdentityName]
  }
}
var bootstrapIdentity = isBootstrap ? bootstrapIdentityDeployment!.outputs.assignedIdentities[0] : { id: '', principalId: '', clientId: '' }

var rootSigningActions = ['Microsoft.KeyVault/vaults/keys/read', 'Microsoft.KeyVault/vaults/keys/sign/action']
resource rootSignerRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, phase, 'firewall-ca-signer')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA ${phase} signer ${resourceGroup().name}'
    description: 'Sign CA certificates. Only the bootstrap job or an approved renewal job may create a key version.'
    assignableScopes: [resourceGroup().id]
    permissions: [{ dataActions: (isBootstrap || rotateRoot) ? concat(rootSigningActions, ['Microsoft.KeyVault/vaults/keys/create/action']) : rootSigningActions }]
  }
}

resource bootstrapSigningAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (isBootstrap) {
  name: guid(rootVault.id, bootstrapIdentityResource.id, rootSignerRole.id)
  scope: rootVault
  properties: {
    principalId: bootstrapIdentity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: rootSignerRole.id
  }
}

resource bootstrapReceiptRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (isBootstrap) {
  name: guid(initialReceipt.id, 'firewall-ca-initial-receipt-writer')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA initial receipt writer ${resourceGroup().name}'
    description: 'Read and write the precreated deployment record for the initial CA receipt.'
    assignableScopes: [resourceGroup().id]
    permissions: [{
      actions: [
        'Microsoft.Resources/deployments/read'
        'Microsoft.Resources/deployments/write'
      ]
    }]
  }
}

resource bootstrapReceiptAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (isBootstrap) {
  name: guid(initialReceipt.id, bootstrapIdentityResource.id, bootstrapReceiptRole!.id)
  scope: initialReceipt
  properties: {
    principalId: bootstrapIdentity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: bootstrapReceiptRole!.id
  }
}

resource issuerSigningAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!isBootstrap) {
  name: guid(rootKey.id, workers[1].id, rootSignerRole.id)
  scope: rootKey
  properties: {
    principalId: workers[1].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: rootSignerRole.id
  }
}

resource bootstrapCertificatePolicy 'Microsoft.KeyVault/vaults/accessPolicies@2026-02-01' = if (isBootstrap) {
  parent: certificateVault
  name: 'add'
  properties: {
    accessPolicies: [{
      tenantId: subscription().tenantId
      objectId: bootstrapIdentity.principalId
      permissions: { certificates: ['Get', 'Create'] }
    }]
  }
}

resource stateRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(stateContainer.id, 'firewall-ca-state')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA state ${resourceGroup().name}'
    description: 'Read, write and lease the dedicated CA state blobs.'
    assignableScopes: [resourceGroup().id]
    permissions: [{
      actions: ['Microsoft.Storage/storageAccounts/blobServices/containers/read']
      dataActions: [
        'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read'
        'Microsoft.Storage/storageAccounts/blobServices/containers/blobs/write'
      ]
    }]
  }
}

resource stateReadRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (!isBootstrap) {
  name: guid(stateContainer.id, 'firewall-ca-state-reader')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA state reader ${resourceGroup().name}'
    description: 'Read the dedicated CA state blobs.'
    assignableScopes: [resourceGroup().id]
    permissions: [{
      actions: ['Microsoft.Storage/storageAccounts/blobServices/containers/read']
      dataActions: ['Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read']
    }]
  }
}

resource bootstrapStateAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (isBootstrap) {
  name: guid(stateContainer.id, bootstrapIdentityResource.id, stateRole.id)
  scope: stateContainer
  properties: {
    principalId: bootstrapIdentity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: stateRole.id
  }
}

resource workerStateAssignments 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (_, index) in workerKinds: if (!isBootstrap) {
  name: guid(stateContainer.id, workers[index].id, index == 0 ? stateReadRole!.id : stateRole.id)
  scope: stateContainer
  properties: {
    principalId: workers[index].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: index == 0 ? stateReadRole!.id : stateRole.id
  }
}]

resource schedulerRequestAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!isBootstrap) {
  name: guid(requestContainer.id, workers[0].id, stateRole.id)
  scope: requestContainer
  properties: {
    principalId: workers[0].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: stateRole.id
  }
}

var blobDataReaderRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')
resource issuerRequestAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!isBootstrap) {
  name: guid(requestContainer.id, workers[1].id, blobDataReaderRoleId)
  scope: requestContainer
  properties: {
    principalId: workers[1].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: blobDataReaderRoleId
  }
}

resource applierRequestAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (rotateRoot) {
  name: guid(requestContainer.id, workers[2].id, stateReadRole!.id)
  scope: requestContainer
  properties: {
    principalId: workers[2].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: stateReadRole!.id
  }
}

resource rootPublicKeyReader 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (rotateRoot) {
  name: guid(rootKey.id, 'firewall-ca-public-key-reader')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA public key reader ${resourceGroup().name}'
    description: 'Verify the selected public signing key without signing privileges.'
    assignableScopes: [resourceGroup().id]
    permissions: [{ dataActions: ['Microsoft.KeyVault/vaults/keys/read'] }]
  }
}

resource rootPublicKeyAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (rotateRoot) {
  name: guid(rootKey.id, workers[2].id, rootPublicKeyReader!.id)
  scope: rootKey
  properties: {
    principalId: workers[2].properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: rootPublicKeyReader!.id
  }
}

var targets = [
  { kind: 'firewallPolicy', id: firewallPolicyResourceId }
  { kind: 'firewall', id: firewallResourceId }
  { kind: 'applicationGateway', id: appGatewayResourceId }
  { kind: 'firewallIdentity', id: caTrust.firewallIdentityResourceId }
]

module corePermissions './core-control-plane.bicep' = [for target in targets: if (!isBootstrap) {
  name: 'firewall-ca-${target.kind}-access'
  scope: resourceGroup(isBootstrap ? resourceGroup().name : split(target.id, '/')[4])
  params: {
    resourceKind: target.kind
    resourceName: last(split(target.id, '/'))
    rootRotationEnabled: rotateRoot
    resourceStem: resourceStem
    gatewayWafPolicyNames: gatewayWafPolicyNames
    schedulerPrincipalId: workers[0].properties.principalId
    issuerPrincipalId: workers[1].properties.principalId
    applierPrincipalId: workers[2].properties.principalId
  }
}]

var commonConfiguration = {
  registries: [{ server: registry.properties.loginServer, identity: imagePullIdentityId }]
  replicaRetryLimit: 0
}
var imagePullLifecycle = [{ identity: imagePullIdentityId, lifecycle: 'None' }]
var commonEnvironment = [
  { name: 'EGAKUMI_CA_STATE_URL', value: '${stateStorage.properties.primaryEndpoints.blob}${stateContainerName}/state.json' }
  { name: 'EGAKUMI_CA_TRUST_JSON', value: string(caTrust) }
]

resource bootstrapJob 'Microsoft.App/jobs@2025-01-01' = if (isBootstrap) {
  name: caJobName(resourceStem, 'bootstrap')
  location: location
  tags: ownershipTags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${bootstrapIdentityResource.id}': {}, '${imagePullIdentityId}': {} }
  }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: union(commonConfiguration, {
      identitySettings: concat(imagePullLifecycle, [{ identity: bootstrapIdentityResource.id, lifecycle: 'Main' }])
      triggerType: 'Manual'
      replicaTimeout: 1200
      manualTriggerConfig: { parallelism: 1, replicaCompletionCount: 1 }
    })
    template: {
      containers: [{
        name: 'worker'
        image: workerImage
        command: ['python']
        args: ['-B', '/app/firewall_ca_worker.py', 'bootstrap']
        env: concat(commonEnvironment, [
          { name: 'AZURE_CLIENT_ID', value: bootstrapIdentity.clientId }
          { name: 'EGAKUMI_CA_BOOTSTRAP_NONCE', value: bootstrapNonce }
          { name: 'EGAKUMI_CA_RECEIPT_ID', value: initialReceipt.id }
        ])
        resources: { cpu: json('0.5'), memory: '1Gi' }
      }]
    }
  }
  dependsOn: [bootstrapSigningAssignment, bootstrapCertificatePolicy, bootstrapStateAssignment, bootstrapReceiptAssignment]
}

var schedule = { scheduler: '0 0 * * *', issuer: '*/5 * * * *', applier: '*/5 * * * *' }
resource scheduledJobs 'Microsoft.App/jobs@2025-01-01' = [for (kind, index) in workerKinds: if (!isBootstrap) {
  name: caJobName(resourceStem, kind)
  location: location
  tags: ownershipTags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${workers[index].id}': {}, '${imagePullIdentityId}': {} }
  }
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: union(commonConfiguration, {
      identitySettings: concat(imagePullLifecycle, [{ identity: workers[index].id, lifecycle: 'Main' }])
      triggerType: 'Schedule'
      replicaTimeout: kind == 'applier' ? 3600 : 1200
      scheduleTriggerConfig: { cronExpression: schedule[kind], parallelism: 1, replicaCompletionCount: 1 }
    })
    template: {
      containers: [{
        name: 'worker'
        image: workerImage
        command: ['python']
        args: ['-B', '/app/firewall_ca_worker.py', kind]
        env: concat(commonEnvironment, [
          { name: 'AZURE_CLIENT_ID', value: workers[index].properties.clientId }
          { name: 'EGAKUMI_CA_REHEARSAL_JSON', value: string(rehearsal) }
          // ARM の string(bool) は True / False を返す。ジョブは小文字の true だけを有効とする。
          { name: 'EGAKUMI_CA_ROOT_ROTATION', value: rotateRoot ? 'true' : 'false' }
        ], kind == 'applier' ? [
          { name: 'EGAKUMI_CA_PROBE_JSON', value: string(probeTarget) }
        ] : [], (kind != 'applier' || rotateRoot) ? [
          { name: 'EGAKUMI_CA_REQUEST_URL', value: '${stateStorage.properties.primaryEndpoints.blob}${requestContainer.name}/request.json' }
        ] : [])
        resources: { cpu: json('0.5'), memory: '1Gi' }
      }]
    }
  }
  dependsOn: [workerStateAssignments, schedulerRequestAssignment, issuerRequestAssignment, issuerSigningAssignment, applierRequestAssignment, rootPublicKeyAssignment, corePermissions, monitor]
}]

var workspaceIdParts = split(logAnalyticsResourceId, '/')
resource caAlertIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: 'id-${resourceStem}-ca-alert'
  scope: resourceGroup(idResourceGroup)
}
module monitor './monitoring.bicep' = if (!isBootstrap && !empty(operationsActionGroupResourceId)) {
  name: '${resourceStem}-firewall-ca-monitor'
  scope: resourceGroup(workspaceIdParts[2], workspaceIdParts[4])
  params: {
    location: location
    resourceStem: resourceStem
    ownershipTags: union(ownershipTags, { module: 'monitor' })
    workspaceName: last(workspaceIdParts)
    operationsActionGroupResourceId: operationsActionGroupResourceId
    notificationLive: notificationLive
    notificationIdentityId: caAlertIdentity.id
    environmentResourceId: environment.id
    scheduledJobNames: toObject(workerKinds, kind => kind, kind => caJobName(resourceStem, kind))
  }
}

output bootstrapJobResourceId string = isBootstrap ? bootstrapJob!.id : ''
output image string = workerImage
output rootRotationActive bool = rotateRoot
output bootstrapIdentityResourceId string = bootstrapIdentity.id
output bootstrapIdentityPrincipalId string = bootstrapIdentity.principalId
output bootstrapSignerRoleDefinitionId string = isBootstrap ? rootSignerRole.id : ''
output bootstrapSignerRoleAssignmentId string = isBootstrap ? bootstrapSigningAssignment!.id : ''
output bootstrapStateRoleAssignmentId string = isBootstrap ? bootstrapStateAssignment!.id : ''
output bootstrapReceiptRoleDefinitionId string = isBootstrap ? bootstrapReceiptRole!.id : ''
output bootstrapReceiptRoleAssignmentId string = isBootstrap ? bootstrapReceiptAssignment!.id : ''
output schedulerJobResourceId string = isBootstrap ? '' : scheduledJobs[0].id
output issuerJobResourceId string = isBootstrap ? '' : scheduledJobs[1].id
output applierJobResourceId string = isBootstrap ? '' : scheduledJobs[2].id
