// Credential Manager接続の操作だけを、個人接続用providerで割り当てられるようにします。
targetScope = 'subscription'

param stem string
param serviceGroupId string

var actions = loadJsonContent('../../config/credential-manager-role-actions.json')
var definitions = [
  { purpose: 'broker', name: 'Credential Manager Broker', actions: actions.broker }
  { purpose: 'reconcile', name: 'Credential Manager Reconciliation', actions: actions.reconcile }
]

resource roles 'Microsoft.Authorization/roleDefinitions@2022-04-01' = [for definition in definitions: {
  name: guid(subscription().id, stem, 'credential-manager', definition.purpose)
  properties: {
    roleName: '${stem} ${definition.name}'
    description: definition.name
    type: 'CustomRole'
    assignableScopes: [serviceGroupId]
    permissions: [{ actions: definition.actions, notActions: [], dataActions: [], notDataActions: [] }]
  }
}]

output ids object = { broker: roles[0].id, reconcile: roles[1].id }
