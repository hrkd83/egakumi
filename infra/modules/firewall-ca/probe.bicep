// Route the signed-chain probe through the target Firewall using an exact destination rule.
targetScope = 'resourceGroup'

param firewallPolicyId string
param firewallIp string
param workerRouteTableId string
param workerNsgId string
param workerSubnetPrefix string
param probeIp string
param probeHost string
@allowed(['/__egakumi_audit_health', '/status-0123456789abcdef'])
param probePath string

var probePrefix = '${probeIp}/32'

resource workerRouteTable 'Microsoft.Network/routeTables@2025-01-01' existing = {
  name: last(split(workerRouteTableId, '/'))
}

resource workerNsg 'Microsoft.Network/networkSecurityGroups@2025-01-01' existing = {
  name: last(split(workerNsgId, '/'))
}

resource firewallPolicy 'Microsoft.Network/firewallPolicies@2025-01-01' existing = {
  name: last(split(firewallPolicyId, '/'))
}

resource inspectionProbeRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  parent: firewallPolicy
  name: 'rcg-firewall-ca-probe'
  properties: {
    priority: 220
    ruleCollections: [{
      name: 'allow-firewall-ca-probe'
      priority: 100
      ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
      action: { type: 'Allow' }
      rules: [{
        name: 'allow-firewall-ca-probe-https'
        ruleType: 'ApplicationRule'
        sourceAddresses: [workerSubnetPrefix]
        protocols: [{ protocolType: 'Https', port: 443 }]
        targetUrls: ['${probeHost}${probePath}']
        terminateTLS: true
      }]
    }]
  }
}

resource probeRoute 'Microsoft.Network/routeTables/routes@2025-01-01' = {
  parent: workerRouteTable
  name: 'firewall-ca-inspection-probe'
  properties: {
    addressPrefix: probePrefix
    nextHopType: 'VirtualAppliance'
    nextHopIpAddress: firewallIp
  }
  dependsOn: [inspectionProbeRules]
}

// The NSG evaluates the final destination IP. The route controls the next hop.
resource probeOutbound 'Microsoft.Network/networkSecurityGroups/securityRules@2025-01-01' = {
  parent: workerNsg
  name: 'allow-firewall-ca-inspection-probe'
  properties: {
    priority: 130
    direction: 'Outbound'
    access: 'Allow'
    protocol: 'Tcp'
    sourceAddressPrefix: workerSubnetPrefix
    sourcePortRange: '*'
    destinationAddressPrefix: probePrefix
    destinationPortRange: '443'
  }
  dependsOn: [probeRoute]
}
