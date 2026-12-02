targetScope = 'resourceGroup'

@allowed(['firewallPolicy', 'firewall', 'applicationGateway', 'firewallIdentity'])
param resourceKind string
param resourceName string
param applierPrincipalId string
param schedulerPrincipalId string
param issuerPrincipalId string

resource firewallPolicy 'Microsoft.Network/firewallPolicies@2025-01-01' existing = { name: resourceName }
resource firewall 'Microsoft.Network/azureFirewalls@2025-01-01' existing = { name: resourceName }
resource applicationGateway 'Microsoft.Network/applicationGateways@2025-01-01' existing = { name: resourceName }
resource firewallIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = { name: resourceName }

var applierActions = {
  firewallPolicy: ['Microsoft.Network/firewallPolicies/read', 'Microsoft.Network/firewallPolicies/write']
  firewall: ['Microsoft.Network/azureFirewalls/read']
  applicationGateway: ['Microsoft.Network/applicationGateways/read', 'Microsoft.Network/applicationGateways/backendhealth/action']
  firewallIdentity: []
}

resource applierRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (resourceKind != 'firewallIdentity') {
  name: guid(resourceGroup().id, resourceKind, resourceName, 'firewall-ca-applier')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA applier ${resourceKind} ${resourceName}'
    description: 'Inspect the selected resource or update only the selected Firewall Policy.'
    assignableScopes: [resourceGroup().id]
    permissions: [{ actions: applierActions[resourceKind] }]
  }
}

resource policyApplier 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (resourceKind == 'firewallPolicy') {
  name: guid(firewallPolicy.id, applierPrincipalId, applierRole!.id)
  scope: firewallPolicy
  properties: {
    principalId: applierPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: applierRole!.id
  }
}

resource firewallApplier 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (resourceKind == 'firewall') {
  name: guid(firewall.id, applierPrincipalId, applierRole!.id)
  scope: firewall
  properties: {
    principalId: applierPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: applierRole!.id
  }
}

resource gatewayApplier 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (resourceKind == 'applicationGateway') {
  name: guid(applicationGateway.id, applierPrincipalId, applierRole!.id)
  scope: applicationGateway
  properties: {
    principalId: applierPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: applierRole!.id
  }
}

// A Policy PUT sends the attached inspection identity along with the certificate reference.
var managedIdentityOperatorRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'f1a07417-d97a-45cb-824c-7a7467783830')
resource firewallIdentityOperator 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (resourceKind == 'firewallIdentity') {
  name: guid(firewallIdentity.id, applierPrincipalId, managedIdentityOperatorRoleId)
  scope: firewallIdentity
  properties: {
    principalId: applierPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: managedIdentityOperatorRoleId
  }
}

resource policyReader 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (resourceKind == 'firewallPolicy') {
  name: guid(resourceGroup().id, resourceName, 'firewall-ca-policy-reader')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA policy reader ${resourceName}'
    description: 'Read the selected Firewall Policy.'
    assignableScopes: [resourceGroup().id]
    permissions: [{ actions: ['Microsoft.Network/firewallPolicies/read'] }]
  }
}

resource policyReaders 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for principalId in [schedulerPrincipalId, issuerPrincipalId]: if (resourceKind == 'firewallPolicy') {
  name: guid(firewallPolicy.id, principalId, 'firewall-ca-policy-reader')
  scope: firewallPolicy
  properties: {
    principalId: principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: policyReader!.id
  }
}]

resource schedulerFirewallReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (resourceKind == 'firewall') {
  name: guid(firewall.id, schedulerPrincipalId, 'firewall-ca-firewall-reader')
  scope: firewall
  properties: {
    principalId: schedulerPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'acdd72a7-3385-48ef-bd42-f606fba81ae7')
  }
}

// Resource-group metadata verifies the core deployment boundary. App Gateway
// backendHealth can be asynchronous and its result requires group-scope reads.
var groupActions = {
  firewallPolicy: ['Microsoft.Resources/subscriptions/resourceGroups/read']
  firewall: []
  applicationGateway: ['Microsoft.Network/locations/operations/read', 'Microsoft.Network/locations/operationResults/read']
  firewallIdentity: []
}
var needsGroupReader = resourceKind == 'firewallPolicy' || resourceKind == 'applicationGateway'

resource groupReader 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (needsGroupReader) {
  name: guid(resourceGroup().id, resourceName, resourceKind, 'firewall-ca-group-reader')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA resource group reader ${resourceKind} ${resourceName}'
    description: 'Verify resource group ownership or poll asynchronous backend health.'
    assignableScopes: [resourceGroup().id]
    permissions: [{ actions: groupActions[resourceKind] }]
  }
}

resource applierGroupAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (needsGroupReader) {
  name: guid(resourceGroup().id, applierPrincipalId, resourceName, resourceKind, 'firewall-ca-group-reader')
  properties: {
    principalId: applierPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: groupReader!.id
  }
}

resource schedulerGroupAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (resourceKind == 'firewallPolicy') {
  name: guid(resourceGroup().id, schedulerPrincipalId, resourceName, 'firewall-ca-group-reader')
  properties: {
    principalId: schedulerPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: groupReader!.id
  }
}
