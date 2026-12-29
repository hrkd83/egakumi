// 通常の公開 Product の所属を変えず、検証した内部操作だけを本人専用にする。
targetScope = 'resourceGroup'

param apimName string

resource service 'Microsoft.ApiManagement/service@2024-05-01' existing = {
  name: apimName
}

resource product 'Microsoft.ApiManagement/service/products@2024-05-01' = {
  parent: service
  name: 'core-responses-relay-users'
  properties: {
    displayName: 'Internal Responses relay'
    description: 'core-owned-responses-relay-v1'
    subscriptionRequired: false
    state: 'notPublished'
  }
}

resource policy 'Microsoft.ApiManagement/service/products/policies@2024-05-01' = {
  parent: product
  name: 'policy'
  properties: {
    format: 'rawxml'
    value: '<policies><inbound><base /></inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>'
  }
}

// 初回関連付けの前に、2 API とも内部呼出しの証明・本人・操作の照合を確認する。
resource membership 'Microsoft.ApiManagement/service/products/apis@2024-05-01' = [for id in ['core-responses-guard', 'core-responses-ws']: {
  parent: product
  name: id
  dependsOn: [policy]
}]
