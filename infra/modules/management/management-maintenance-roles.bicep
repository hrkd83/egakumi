// 担当者が保守時に使うカスタムロールを定義します。
// 割当は作業ごとに、対象資源のスコープで担当者本人に行います。
targetScope = 'subscription'

@minLength(1)
@description('構築した製品名と環境名の共通名。ロール定義の安定した名前に使う内部入力です。')
param resourceStem string

// 日常のログ照会にはLog Analyticsの権限を使います。
// Dev APIトークンを発行できる以下のロールは、必要な作業中だけ対象AppまたはJobに割り当てます。
var appDevActions = [
  'Microsoft.App/containerApps/read'
  'Microsoft.App/containerApps/revisions/read'
  'Microsoft.App/containerApps/revisions/replicas/read'
  'Microsoft.App/containerApps/getAuthToken/action'
]

var definitions = [
  {
    key: 'appLiveLogs'
    name: 'ACA app live diagnostics operator'
    description: 'Temporarily obtain a Dev API token and stream console or system logs for a specific Container App.'
    actions: appDevActions
    dataActions: ['Microsoft.App/containerApps/logstream/action']
  }
  {
    key: 'appExec'
    name: 'ACA app exec operator'
    description: 'Temporarily obtain a Dev API token and execute commands in a specific Container App.'
    actions: appDevActions
    dataActions: ['Microsoft.App/containerApps/exec/action']
  }
  {
    key: 'jobLiveLogs'
    name: 'ACA job live diagnostics operator'
    description: 'Temporarily obtain a Dev API token and stream execution logs for a specific Container Apps Job.'
    actions: [
      'Microsoft.App/jobs/read'
      'Microsoft.App/jobs/*/read'
      'Microsoft.App/jobs/getAuthToken/action'
    ]
    dataActions: ['Microsoft.App/jobs/logstream/action']
  }
]

resource roles 'Microsoft.Authorization/roleDefinitions@2022-04-01' = [for definition in definitions: {
  name: guid(subscription().id, resourceStem, 'management-maintenance', definition.key)
  properties: {
    roleName: '${resourceStem} management ${definition.name}'
    description: definition.description
    type: 'CustomRole'
    assignableScopes: [subscription().id]
    permissions: [{
      actions: definition.actions
      notActions: []
      dataActions: definition.dataActions
      notDataActions: []
    }]
  }
}]

output roleDefinitionIds object = {
  appLiveLogs: roles[0].id
  appExec: roles[1].id
  jobLiveLogs: roles[2].id
}
