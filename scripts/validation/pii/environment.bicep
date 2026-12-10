targetScope = 'resourceGroup'

@description('一時検証のリソース名に使う、小文字の英数字とハイフンの接頭辞。')
@minLength(3)
@maxLength(24)
param resourcePrefix string

@description('APIM ConsumptionとAzure Languageを利用できる検証リージョン。')
param location string = resourceGroup().location

@description('一時検証用APIMの発行者メール。')
param publisherEmail string = 'validation@example.com'

@description('一時検証用APIMの発行者名。')
param publisherName string = 'Egakumi PII validation'

var suffix = uniqueString(resourceGroup().id)
var tags = {
  application: 'egakumi'
  purpose: 'pii-masking-validation'
  lifecycle: 'temporary'
}

resource apim 'Microsoft.ApiManagement/service@2024-05-01' = {
  name: '${resourcePrefix}-apim-${suffix}'
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  sku: {
    name: 'Consumption'
    capacity: 0
  }
  properties: {
    publisherEmail: publisherEmail
    publisherName: publisherName
  }
}

resource language 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: '${resourcePrefix}-lang-${suffix}'
  location: location
  tags: tags
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  properties: {
    customSubDomainName: '${resourcePrefix}-lang-${suffix}'
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

// 基盤のPII経路と同じCognitive Services Language Readerを対象アカウントに限定して割り当てる。
var languageReaderRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7628b7b8-a8b2-4cdc-b46f-e9b35248918e')

resource languageReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(language.id, apim.id, languageReaderRoleId)
  scope: language
  properties: {
    principalId: apim.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: languageReaderRoleId
  }
}

output apimName string = apim.name
output languageName string = language.name
