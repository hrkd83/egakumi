// ACA環境を作る前に機能させる管理通信の共通許可先です。
@export()
func acaPlatformNetworkRules(sourceAddresses array) array => [
  {
    name: 'allow-aca-monitor'
    ruleType: 'NetworkRule'
    sourceAddresses: sourceAddresses
    destinationAddresses: ['AzureMonitor']
    destinationPorts: ['443']
    ipProtocols: ['TCP']
  }
  {
    name: 'allow-aca-entra'
    ruleType: 'NetworkRule'
    sourceAddresses: sourceAddresses
    destinationAddresses: ['AzureActiveDirectory']
    destinationPorts: ['443']
    ipProtocols: ['TCP']
  }
]

@export()
func acaPlatformApplicationRules(sourceAddresses array, entraLoginHost string) array => [
  {
    name: 'allow-aca-mcr'
    ruleType: 'ApplicationRule'
    sourceAddresses: sourceAddresses
    protocols: [{ protocolType: 'Https', port: 443 }]
    targetFqdns: ['mcr.microsoft.com', '*.data.mcr.microsoft.com']
    terminateTLS: false
  }
  {
    name: 'allow-aca-platform-packages'
    ruleType: 'ApplicationRule'
    sourceAddresses: sourceAddresses
    protocols: [{ protocolType: 'Https', port: 443 }]
    targetFqdns: ['packages.aks.azure.com', 'acs-mirror.azureedge.net']
    terminateTLS: false
  }
  {
    name: 'allow-aca-managed-identity'
    ruleType: 'ApplicationRule'
    sourceAddresses: sourceAddresses
    protocols: [{ protocolType: 'Https', port: 443 }]
    targetFqdns: [
      '*.identity.azure.net'
      entraLoginHost
      '*.${entraLoginHost}'
      '*.login.microsoft.com'
      'login.microsoft.com'
    ]
    terminateTLS: false
  }
]
