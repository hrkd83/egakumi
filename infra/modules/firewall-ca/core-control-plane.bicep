targetScope = 'resourceGroup'

@allowed(['firewallPolicy', 'firewall', 'applicationGateway', 'firewallIdentity'])
param resourceKind string
param resourceName string
param rootRotationEnabled bool
param resourceStem string
param gatewayWafPolicyNames string[]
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
  applicationGateway: concat([
    'Microsoft.Network/applicationGateways/read'
    'Microsoft.Network/applicationGateways/backendhealth/action'
  ], rootRotationEnabled ? ['Microsoft.Network/applicationGateways/write'] : [])
  firewallIdentity: []
}

resource applierRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (resourceKind != 'firewallIdentity') {
  name: guid(resourceGroup().id, resourceKind, resourceName, 'firewall-ca-applier')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA applier ${resourceKind} ${resourceName}'
    description: 'Inspect the selected resource and update the Firewall Policy or approved Application Gateway.'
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

// A Gateway PUT resubmits its identity, subnet, frontend IP and attached WAF policies.
// Grant the corresponding linked-resource permissions at those exact scopes only.
var configureGatewayLinks = rootRotationEnabled && resourceKind == 'applicationGateway'
var subnetNames = loadJsonContent('../network/subnet-names.json')
resource gatewayIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: 'id-${resourceStem}-certificate'
}
resource gatewayIdentityOperator 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (rootRotationEnabled && resourceKind == 'firewallIdentity') {
  name: guid(gatewayIdentity.id, applierPrincipalId, managedIdentityOperatorRoleId)
  scope: gatewayIdentity
  properties: {
    principalId: applierPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: managedIdentityOperatorRoleId
  }
}
resource gatewayNetwork 'Microsoft.Network/virtualNetworks@2025-01-01' existing = {
  name: 'vnet-${resourceStem}'
}
resource gatewaySubnet 'Microsoft.Network/virtualNetworks/subnets@2025-01-01' existing = {
  parent: gatewayNetwork
  name: subnetNames.agw
}
resource gatewayPublicIp 'Microsoft.Network/publicIPAddresses@2025-01-01' existing = {
  name: 'pip-agw-${resourceStem}'
}
resource gatewayWaf 'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies@2025-01-01' existing = [for policy in gatewayWafPolicyNames: {
  name: policy
}]
resource gatewayLinkRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = if (configureGatewayLinks) {
  name: guid(applicationGateway.id, 'firewall-ca-linked-resources')
  properties: {
    type: 'CustomRole'
    roleName: 'Firewall CA Gateway linked resources ${resourceName}'
    description: 'Keep existing Gateway subnet, frontend IP and WAF bindings during a trust update.'
    assignableScopes: [resourceGroup().id]
    permissions: [{
      actions: [
        'Microsoft.Network/virtualNetworks/subnets/read'
        'Microsoft.Network/virtualNetworks/subnets/join/action'
        'Microsoft.Network/publicIPAddresses/read'
        'Microsoft.Network/publicIPAddresses/join/action'
        'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies/read'
        'Microsoft.Network/ApplicationGatewayWebApplicationFirewallPolicies/join/action'
      ]
    }]
  }
}
var gatewayLinkProperties = {
  principalId: applierPrincipalId
  principalType: 'ServicePrincipal'
  roleDefinitionId: gatewayLinkRole!.id
}
resource gatewaySubnetJoin 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (configureGatewayLinks) {
  name: guid(gatewaySubnet.id, applierPrincipalId, gatewayLinkRole!.id)
  scope: gatewaySubnet
  properties: gatewayLinkProperties
}
resource gatewayPublicIpJoin 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (configureGatewayLinks) {
  name: guid(gatewayPublicIp.id, applierPrincipalId, gatewayLinkRole!.id)
  scope: gatewayPublicIp
  properties: gatewayLinkProperties
}
resource gatewayWafJoins 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (_, i) in gatewayWafPolicyNames: if (configureGatewayLinks) {
  name: guid(gatewayWaf[i].id, applierPrincipalId, gatewayLinkRole!.id)
  scope: gatewayWaf[i]
  properties: gatewayLinkProperties
}]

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
