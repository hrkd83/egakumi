// 初回登録専用。検証済みドメインを参照する link では再作成しない。
targetScope = 'resourceGroup'

@description('通知用 Email Communication Services の名前')
@minLength(1)
@maxLength(63)
param emailServiceName string

@description('両サービスで共通のデータ保管地域。Azure リソースの location は global。')
@minLength(1)
param dataLocation string

@description('送信専用のカスタムサブドメイン。架空例は alerts.example.com。')
@minLength(3)
@maxLength(253)
param domainName string

param tags object = {}

resource emailService 'Microsoft.Communication/emailServices@2026-03-18' = {
  name: emailServiceName
  location: 'global'
  tags: tags
  properties: {
    dataLocation: dataLocation
  }
}

resource registration 'Microsoft.Communication/emailServices/domains@2026-03-18' = {
  parent: emailService
  name: domainName
  location: 'global'
  tags: tags
  properties: {
    domainManagement: 'CustomerManaged'
    userEngagementTracking: 'Disabled'
  }
}
