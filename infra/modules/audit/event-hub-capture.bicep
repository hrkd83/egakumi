targetScope = 'resourceGroup'

param stem string
param storageAccountName string
param capacity object

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}

resource capture 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: 'id-${stem}-audit-capture'
}

resource namespace 'Microsoft.EventHub/namespaces@2024-01-01' existing = {
  name: 'ehns-${stem}-audit'
}

// Called in postprovision after the namespace and the runtime Capture role
// have both been provisioned. This deployment writes only the Event Hub.
resource eventHub 'Microsoft.EventHub/namespaces/eventhubs@2024-01-01' = {
  parent: namespace
  name: 'payload-audit'
  properties: {
    status: 'Active'
    partitionCount: capacity.partitions
    retentionDescription: { cleanupPolicy: 'Delete', retentionTimeInHours: capacity.retentionDays * 24 }
    captureDescription: {
      enabled: true
      encoding: 'Avro'
      intervalInSeconds: 300
      sizeLimitInBytes: 104857600
      skipEmptyArchives: true
      destination: {
        name: 'EventHubArchive.AzureBlockBlob'
        identity: { type: 'UserAssigned', userAssignedIdentity: capture.id }
        properties: {
          storageAccountResourceId: storage.id
          blobContainer: 'gateway-audit-payload'
          archiveNameFormat: '{Namespace}/{EventHub}/{Year}/{Month}/{Day}/{Hour}/{Minute}/{Second}/{PartitionId}'
        }
      }
    }
  }
}

output eventHubId string = eventHub.id
