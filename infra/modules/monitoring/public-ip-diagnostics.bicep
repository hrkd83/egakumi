param resourceStem string
param publicIpNames object
param settings object

var targets = items(publicIpNames)

resource publicIps 'Microsoft.Network/publicIPAddresses@2025-01-01' existing = [for target in targets: {
  name: target.value
}]

resource publicIpMetrics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = [for (target, i) in targets: {
  scope: publicIps[i]
  name: 'diag-${resourceStem}-pip-${target.key}'
  properties: settings[target.key]
}]
