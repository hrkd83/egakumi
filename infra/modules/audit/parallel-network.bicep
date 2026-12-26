// Optional development-only ARM access for the parallel job. Deploy to the network RG only.
targetScope = 'resourceGroup'

@description('payloadAuditBootstrap.plan from the same core deployment')
param plan object

var group = resourceGroup()
var stem = '${group.tags['azd-env-name']}-${group.tags['azd-product']}'
var subnetNames = loadJsonContent('../network/subnet-names.json')
var developmentHub = loadJsonContent('../../config/capacity/event-hubs.json').profiles.dev.auditEventHubs

resource auditNamespace 'Microsoft.EventHub/namespaces@2024-01-01' existing = {
  scope: resourceGroup('rg-${stem}-monitor')
  name: 'evhns-${stem}-audit'
}
resource indexEnvironment 'Microsoft.App/managedEnvironments@2025-07-01' existing = {
  scope: resourceGroup('rg-${stem}-monitor')
  name: 'cae-${stem}-audit-index'
}
resource vnet 'Microsoft.Network/virtualNetworks@2025-01-01' existing = {
  name: 'vnet-${stem}'
}
resource indexSubnet 'Microsoft.Network/virtualNetworks/subnets@2025-01-01' existing = {
  parent: vnet
  name: subnetNames.index
}
resource firewallPolicy 'Microsoft.Network/firewallPolicies@2025-01-01' existing = {
  name: 'afwp-${stem}'
}

// Reject a plan from another subscription or environment, and an index CAE moved off its subnet.
var validTarget = !contains([
  group.name =~ 'rg-${stem}-nw'
  group.tags.module == 'nw'
  environment().name == 'AzureCloud'
  plan.tags['azd-env-name'] == group.tags['azd-env-name']
  plan.tags['azd-product'] == group.tags['azd-product']
  plan.indexEnvironmentId =~ indexEnvironment.id
  plan.eventHubNamespace == auditNamespace.name
  auditNamespace.sku.name == developmentHub.sku
  indexEnvironment.properties.vnetConfiguration.infrastructureSubnetId =~ indexSubnet.id
], false)

resource historyArm 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  parent: firewallPolicy
  name: 'rcg-audit-history-arm'
  properties: {
    priority: 345
    ruleCollections: [{
      name: 'audit-history-https'
      priority: 100
      ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
      action: { type: 'Allow' }
      rules: [{
        name: 'allow-index-arm'
        ruleType: 'ApplicationRule'
        sourceAddresses: [validTarget ? indexSubnet.properties.addressPrefix! : fail('The network and development audit plan do not match.')]
        protocols: [{ protocolType: 'Https', port: 443 }]
        targetFqdns: [split(environment().resourceManager, '/')[2]]
        terminateTLS: false
      }]
    }]
  }
}
