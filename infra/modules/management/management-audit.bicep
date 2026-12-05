// Windows管理VMのホスト時刻同期とログオン監査を、Azure Managed Run Commandで設定します。

targetScope = 'resourceGroup'
@description('操作対象となるWindows管理VMの名前。')
param vmName string
@minLength(1)
@maxLength(20)
@description('対象VMと同じ初期ローカル管理者名。無効化の対象を照合するために使用します。')
param adminUsername string
@description('このリソース群を配置する Azure リージョン。')
param location string
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object

resource vm 'Microsoft.Compute/virtualMachines@2024-07-01' existing = { name: vmName }
resource audit 'Microsoft.Compute/virtualMachines/runCommands@2024-07-01' = {
  parent: vm
  name: 'configure-windows-management'
  location: location
  tags: tags
  properties: {
    source: { script: replace(loadTextContent('../../guest/configure-management-windows.ps1'), '\r\n', '\n') }
    parameters: [{ name: 'AdminUsername', value: adminUsername }]
    asyncExecution: false
    timeoutInSeconds: 300
    treatFailureAsDeploymentFailure: true
  }
}
