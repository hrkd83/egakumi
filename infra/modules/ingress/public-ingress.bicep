// Only called after the initial certificate execution and its receipt were verified.
targetScope = 'subscription'

param gatewayPlan object
param ingressMonitoringPlan object
@secure()
param l7IngressSecret string
@secure()
param firewallRootCaData string

module certificateReader 'application-gateway-certificate-access.bicep' = {
  name: '${gatewayPlan.resourceStem}-public-certificate-reader'
  scope: resourceGroup(gatewayPlan.vaultResourceGroup)
  params: {
    vaultName: gatewayPlan.certificateVaultName
    certificateName: gatewayPlan.certificateName
    principalId: gatewayPlan.certificateReaderPrincipalId
  }
}

module gateway 'application-gateway.bicep' = {
  name: '${gatewayPlan.resourceStem}-gateway'
  scope: resourceGroup(gatewayPlan.networkResourceGroup)
  params: {
    diagnosticSettingProperties: gatewayPlan.diagnosticSettingProperties
    productName: gatewayPlan.productName
    environmentName: gatewayPlan.environmentName
    resourceStem: gatewayPlan.resourceStem
    wafPolicyIdentifier: gatewayPlan.wafPolicyIdentifier
    location: gatewayPlan.location
    tags: gatewayPlan.tags
    subnetId: gatewayPlan.subnetId
    publicIpId: gatewayPlan.publicIpId
    publicIpAddress: gatewayPlan.publicIpAddress
    apimPrivateIp: gatewayPlan.apimPrivateIp
    auditBackendIp: gatewayPlan.?auditBackendIp ?? ''
    auditBackendHost: gatewayPlan.?auditBackendHost ?? ''
    portalHostName: gatewayPlan.portalHostName
    portalBackendIp: gatewayPlan.portalBackendIp
    portalBackendHost: gatewayPlan.portalBackendHost
    apimHostName: gatewayPlan.apimHostName
    publicHostName: gatewayPlan.publicHostName
    keyVaultCertificateSecretId: gatewayPlan.keyVaultCertificateSecretId
    certificateIdentityId: gatewayPlan.certificateIdentityId
    skuName: gatewayPlan.skuName
    autoscaleMinCapacity: gatewayPlan.autoscaleMinCapacity
    autoscaleMaxCapacity: gatewayPlan.autoscaleMaxCapacity
    zones: gatewayPlan.zones
    wafMode: gatewayPlan.wafMode
    wafMaxRequestBodySizeInKb: gatewayPlan.wafMaxRequestBodySizeInKb
    wafRequestBodyInspectLimitInKb: gatewayPlan.wafRequestBodyInspectLimitInKb
    wafFileUploadLimitInMb: gatewayPlan.wafFileUploadLimitInMb
    wafCustomRules: gatewayPlan.wafCustomRules
    wafExclusions: gatewayPlan.wafExclusions
    publishedApiPaths: gatewayPlan.publishedApiPaths
    documentUploadPaths: gatewayPlan.documentUploadPaths
    speechRawBodyPaths: gatewayPlan.speechRawBodyPaths
    backendRequestTimeoutSeconds: gatewayPlan.backendRequestTimeoutSeconds
    l7IngressSecret: l7IngressSecret
    firewallRootCaData: firewallRootCaData
  }
  dependsOn: [certificateReader]
}

module monitoringBindings '../monitoring/monitoring-bindings.bicep' = {
  name: '${gatewayPlan.resourceStem}-monitoring-bindings'
  scope: resourceGroup(ingressMonitoringPlan.resourceGroup)
  params: {
    resourceStem: ingressMonitoringPlan.resourceStem
    location: ingressMonitoringPlan.location
    tags: ingressMonitoringPlan.tags
    monitoring: ingressMonitoringPlan.monitoring
    storage: ingressMonitoringPlan.storage
    apimId: ingressMonitoringPlan.apimId
    firewallId: ingressMonitoringPlan.firewallId
    networkResourceIds: ingressMonitoringPlan.networkResourceIds
    resourceGroupIds: ingressMonitoringPlan.resourceGroupIds
    enableLogAlerts: ingressMonitoringPlan.enableLogAlerts
    apimSkuName: ingressMonitoringPlan.apimSkuName
    appInsightsIngestionWarningGb: ingressMonitoringPlan.appInsightsIngestionWarningGb
    telemetryPublisherPrincipalIds: ingressMonitoringPlan.telemetryPublisherPrincipalIds
    certificateMonitoring: ingressMonitoringPlan.certificateMonitoring
    payloadAuditMonitoring: ingressMonitoringPlan.?payloadAuditMonitoring ?? {}
    appGatewayId: gateway.outputs.applicationGateway.id
  }
}

// 公開入口の確定した ID だけをブックに渡す。証明書やシークレットは不要。
module healthWorkbook '../monitoring/workbook/main.bicep' = {
  name: '${gatewayPlan.resourceStem}-daily-health'
  scope: resourceGroup(ingressMonitoringPlan.resourceGroup)
  params: {
    location: ingressMonitoringPlan.location
    tags: ingressMonitoringPlan.tags
    resourceStem: ingressMonitoringPlan.resourceStem
    workspaceId: ingressMonitoringPlan.monitoring.workspaceId
    appInsightsId: ingressMonitoringPlan.monitoring.appInsightsId
    gatewayId: gateway.outputs.applicationGateway.id
    apimId: ingressMonitoringPlan.apimId
    firewallId: ingressMonitoringPlan.firewallId
    resourceGroupIds: ingressMonitoringPlan.resourceGroupIds
    archiveIds: map(ingressMonitoringPlan.storage.collectorKeys, key => ingressMonitoringPlan.storage[key].id)
    audit: ingressMonitoringPlan.?payloadAuditMonitoring ?? {}
    wafEnabled: gatewayPlan.skuName == 'WAF_v2'
    piiEnabled: ingressMonitoringPlan.health.piiAvailable
  }
}

module healthDashboard '../monitoring/grafana/main.bicep' = {
  name: '${gatewayPlan.resourceStem}-resource-health'
  scope: resourceGroup(ingressMonitoringPlan.resourceGroup)
  params: {
    location: ingressMonitoringPlan.location
    tags: ingressMonitoringPlan.tags
    resourceStem: ingressMonitoringPlan.resourceStem
    workspaceId: ingressMonitoringPlan.monitoring.workspaceId
    gatewayId: gateway.outputs.applicationGateway.id
    apimId: ingressMonitoringPlan.apimId
    firewallId: ingressMonitoringPlan.firewallId
    archives: map(ingressMonitoringPlan.storage.collectorKeys, key => {
      role: startsWith(key, 'collectFoundry-') ? split(key, '-')[1] : key
      id: ingressMonitoringPlan.storage[key].id
      region: ingressMonitoringPlan.storage[key].location
    })
    audit: ingressMonitoringPlan.?payloadAuditMonitoring ?? {}
    health: ingressMonitoringPlan.health
  }
}

output gateway object = gateway.outputs.applicationGateway
