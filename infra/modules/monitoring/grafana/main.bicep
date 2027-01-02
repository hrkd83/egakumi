targetScope = 'resourceGroup'

param location string
param tags object
param resourceStem string

// 第5章の再配備でも、第17章で管理する dashboardDefinitions/default は更新しない。
resource board 'Microsoft.Dashboard/dashboards@2025-09-01-preview' = {
  name: 'dash-${resourceStem}-health'
  location: location
  tags: tags
  properties: {}
}
