// プライベートIPを持つWindows Server管理VMです。担当者のEntra RDPと復旧用Run Commandを支えます。

targetScope = 'resourceGroup'

@minLength(1)
@description('全リソース名の製品名部分。例は egakumi です。')
param productName string
@minLength(1)
@description('同じ製品内の環境を区別する名前。test / dev / prod など。名前自体で設定は切り替えません。')
param environmentName string
@description('環境名と製品名をこの順で連結した共通名。作成と更新で同じ値を使います。')
param resourceStem string = '${environmentName}-${productName}'
@description('このリソース群を配置する Azure リージョン。')
param location string
@description('製品・環境・所有者等を整理するタグ。資格情報や個人情報を入れません。')
param tags object = {}
@minLength(1)
@description('この資源の NIC や内部入口を接続するサブネットの完全なリソース ID。')
param subnetId string
@minLength(1)
@description('Windowsイベントと性能値を収集するDCRのID。')
param windowsDataCollectionRuleId string
@description('同じ管理VMの再配備時に、既存の割当を維持するために実機から確認したID。')
param existingUserAssignedIdentities object = {}
@description('管理VMのサイズ。リージョンの利用枠とディスク・NICの対応を事前確認します。')
param vmSize string = 'Standard_D2s_v5'
@description('Entra RDPとAzure Update Managerに対応する、Desktop Experience付きのWindows Server x64 Gen2イメージ。')
param imageReference object
@allowed(['SCSI', 'NVMe'])
@description('VM のディスク接続方式（SCSI / NVMe）。選択サイズとイメージの対応が必要です。')
param diskControllerType string = 'SCSI'
@minValue(128)
@description('管理VMのOSディスク容量（GiB）。Windowsと保守ツールの領域を含みます。')
param osDiskSizeGB int = 128
@allowed(['Standard_LRS', 'StandardSSD_LRS', 'Premium_LRS'])
@description('管理 VM の OS ディスク SKU。保持中は VM 停止後もディスク料金が発生します。')
param osDiskSku string = 'StandardSSD_LRS'
@description('対応 VM サイズで高速ネットワークを有効にするか。')
param enableAcceleratedNetworking bool = true
@description('対応サイズでホスト上のディスク暗号化を有効にするか。')
param encryptionAtHost bool = true
@minLength(1)
@maxLength(20)
@description('Windowsの初期構築で作成し、ゲスト初期化後に無効化するローカル管理者名。')
param adminUsername string
@maxLength(123)
@secure()
@description('初回作成時のみ保護された入力から渡すローカル管理者パスワード。既存VMでは空値を指定します。')
param adminPassword string
@allowed(['ImageDefault', 'AutomaticByPlatform'])
@description('Azure Update ManagerによるWindowsの定期評価方式。')
param patchAssessmentMode string = 'AutomaticByPlatform'
@allowed(['AutomaticByOS', 'AutomaticByPlatform'])
@description('Windowsのパッチ適用方式。既定ではAzureが安全性を確認して適用します。')
param patchMode string = 'AutomaticByPlatform'

// Windowsの15文字制限に収まる、環境ごとのコンピューター名。
var computerName = 'mg-${take(uniqueString(resourceGroup().id, resourceStem), 12)}'

// 管理 VM のプライベート NIC。Public IP を付けず、外向きはサブネットの UDR を使います。
resource nic 'Microsoft.Network/networkInterfaces@2024-05-01' = {
  name: 'nic-${resourceStem}-management'
  location: location
  tags: tags
  properties: {
    enableAcceleratedNetworking: enableAcceleratedNetworking
    enableIPForwarding: false
    ipConfigurations: [{
      name: 'ipconfig-primary'
      properties: {
        primary: true
        privateIPAllocationMethod: 'Dynamic'
        privateIPAddressVersion: 'IPv4'
        subnet: { id: subnetId }
      }
    }]
  }
}

var osDiskName = 'osdisk-${resourceStem}-management'

// Trusted LaunchのWindows管理VM。Azure VM AgentがEntra拡張とRun Commandを支えます。
resource vm 'Microsoft.Compute/virtualMachines@2024-11-01' = {
  name: 'vm-${resourceStem}-management'
  location: location
  tags: tags
  identity: empty(existingUserAssignedIdentities) || !empty(adminPassword) ? { type: 'SystemAssigned' } : {
    type: 'SystemAssigned, UserAssigned'
    userAssignedIdentities: existingUserAssignedIdentities
  }
  properties: {
    hardwareProfile: { vmSize: vmSize }
    securityProfile: {
      securityType: 'TrustedLaunch'
      encryptionAtHost: encryptionAtHost
      uefiSettings: { secureBootEnabled: true, vTpmEnabled: true }
    }
    osProfile: union({
      computerName: computerName
      adminUsername: adminUsername
      allowExtensionOperations: true
      windowsConfiguration: {
        provisionVMAgent: true
        enableAutomaticUpdates: true
        patchSettings: {
          patchMode: patchMode
          assessmentMode: patchAssessmentMode
          enableHotpatching: patchMode == 'AutomaticByPlatform'
        }
      }
    }, empty(adminPassword) ? {} : { adminPassword: adminPassword })
    storageProfile: {
      diskControllerType: diskControllerType
      imageReference: imageReference
      osDisk: {
        name: osDiskName
        osType: 'Windows'
        createOption: 'FromImage'
        caching: 'ReadWrite'
        diskSizeGB: osDiskSizeGB
        managedDisk: { storageAccountType: osDiskSku }
        deleteOption: 'Delete'
      }
      dataDisks: []
    }
    networkProfile: {
      networkInterfaces: [{ id: nic.id, properties: { primary: true, deleteOption: 'Delete' } }]
    }
    diagnosticsProfile: { bootDiagnostics: { enabled: true } }
  }
}

// ComputeがVMと同時に作成するOSディスクへタグを設定します。
resource osDisk 'Microsoft.Compute/disks@2024-03-02' existing = {
  name: osDiskName
}
resource osDiskTags 'Microsoft.Resources/tags@2021-04-01' = {
  name: 'default'
  scope: osDisk
  properties: { tags: tags }
  dependsOn: [vm]
}

// Entra RDPの認可は、VMへのユーザーロール割り当てで制御します。
resource entraLogin 'Microsoft.Compute/virtualMachines/extensions@2024-11-01' = {
  parent: vm
  name: 'AADLoginForWindows'
  location: location
  tags: tags
  properties: {
    publisher: 'Microsoft.Azure.ActiveDirectory'
    type: 'AADLoginForWindows'
    typeHandlerVersion: '1.0'
    autoUpgradeMinorVersion: true
    // 空オブジェクトは拡張機能が MDM 設定として扱うため、Entra サインインのみの場合は null を渡します。
    settings: null
  }
}

// Windows用Azure Monitor Agent。DCRで指定したイベントと性能値を送ります。
resource monitorAgent 'Microsoft.Compute/virtualMachines/extensions@2024-11-01' = {
  parent: vm
  name: 'AzureMonitorWindowsAgent'
  location: location
  tags: tags
  properties: {
    publisher: 'Microsoft.Azure.Monitor'
    type: 'AzureMonitorWindowsAgent'
    typeHandlerVersion: '1.0'
    autoUpgradeMinorVersion: true
    enableAutomaticUpgrade: true
    settings: {}
  }
}

// VMとWindows DCRの関連付け。
resource collectionAssociation 'Microsoft.Insights/dataCollectionRuleAssociations@2023-03-11' = {
  scope: vm
  name: '${resourceStem}-windows-monitor'
  properties: { dataCollectionRuleId: windowsDataCollectionRuleId }
}

var managementVmResult = {
  id: vm.id
  name: vm.name
  principalId: vm.identity.principalId
  tenantId: vm.identity.tenantId
  vmId: vm.properties.vmId
  nicId: nic.id
  privateIp: nic.properties.ipConfigurations[0].properties.privateIPAddress
  computerName: computerName
  osDiskId: vm.properties.storageProfile.osDisk.managedDisk.id
}

output managementVm object = managementVmResult
