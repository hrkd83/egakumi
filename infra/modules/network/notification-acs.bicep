// 第08章のDNS検証とリンクが完了した専用ACSに、通知サブネットからだけ到達させる。
targetScope = 'resourceGroup'

param stem string
param monitoringGroup string
param firewallPolicyName string
param mailPrefix string

var suffix = uniqueString(subscription().id, stem, 'notification')
resource acs 'Microsoft.Communication/communicationServices@2026-03-18' existing = {
  scope: resourceGroup(monitoringGroup)
  name: 'acs-${stem}-${suffix}'
}

// 第05章の配備記録だけでなく、実際の送信サブネットとも送信元を照合する。
var subnetNames = loadJsonContent('subnet-names.json')
resource mailSubnet 'Microsoft.Network/virtualNetworks/subnets@2025-01-01' existing = {
  name: 'vnet-${stem}/${subnetNames.mail}'
}

func isRegionLabel(label string) bool => !empty(label) && length(label) <= 63 && !startsWith(label, '-') && !endsWith(label, '-') && empty(filter(
    range(0, length(label)), i => !contains('abcdefghijklmnopqrstuvwxyz0123456789-', substring(label, i, 1))
  ))

// リージョン名を含む形式にも対応。任意のホスト名を入力する項目は設けない。
var observedHost = toLower(acs.properties.hostName ?? '')
var labels = split(observedHost, '.')
var region = length(labels) == 5 ? labels[1] : ''
var expectedHost = isRegionLabel(region) ? '${acs.name}.${region}.communication.azure.com' : '${acs.name}.communication.azure.com'
var approved = [
  firewallPolicyName == 'afwp-${stem}'
  monitoringGroup == 'rg-${stem}-monitor'
  observedHost == expectedHost
  acs.properties.disableLocalAuth == true
  length(acs.properties.linkedDomains ?? []) == 1
  endsWith(mailPrefix, '/27')
  mailSubnet.properties.addressPrefix == mailPrefix
  mailSubnet.properties.defaultOutboundAccess == false
]
var serviceHost = contains(approved, false) ? fail('Verify the dedicated notification host and private sender subnet.') : observedHost

resource policy 'Microsoft.Network/firewallPolicies@2025-01-01' existing = { name: firewallPolicyName }
resource firewallRules 'Microsoft.Network/firewallPolicies/ruleCollectionGroups@2025-01-01' = {
  parent: policy
  name: 'rcg-notification-acs'
  properties: {
    priority: 381
    ruleCollections: [
      {
        name: 'mail-acs-https'
        priority: 300
        ruleCollectionType: 'FirewallPolicyFilterRuleCollection'
        action: { type: 'Allow' }
        rules: [{
          name: 'allow-notification-acs-email-https'
          ruleType: 'ApplicationRule'
          sourceAddresses: [mailPrefix]
          protocols: [{ protocolType: 'Https', port: 443 }]
          targetFqdns: [serviceHost]
          terminateTLS: false
        }]
      }
    ]
  }
}
