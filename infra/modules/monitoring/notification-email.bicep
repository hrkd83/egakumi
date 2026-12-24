// 新規の専用リソースを増分モードで配備する。既存の共用 ACS に適用すると他のリンクを上書きする。
targetScope = 'resourceGroup'

@description('prepare で送信ドメインを登録。ポータルで DNS レコードを確認・設定し、検証完了後に link を実行する。')
param phase 'prepare' | 'link' = 'prepare'

@description('通知用 Email Communication Services の名前')
@minLength(1)
@maxLength(63)
param emailServiceName string

@description('通知専用の Azure Communication Services の名前')
@minLength(1)
@maxLength(63)
param communicationServiceName string

@description('両サービスで共通のデータ保管地域。Azure リソースの location は global。')
@minLength(1)
param dataLocation string

@description('送信専用のカスタムサブドメイン。架空例は alerts.example.com。')
@minLength(3)
@maxLength(253)
param domainName string

@description('MailFrom のローカル部。既定以外は送信枠を引き上げた独自ドメインでのみ利用可能。')
@minLength(1)
@maxLength(64)
param senderUsername string = 'DoNotReply'

param tags object = {}

resource emailService 'Microsoft.Communication/emailServices@2026-03-18' = if (phase == 'prepare') {
  name: emailServiceName
  location: 'global'
  tags: tags
  properties: {
    dataLocation: dataLocation
  }
}

resource registration 'Microsoft.Communication/emailServices/domains@2026-03-18' = if (phase == 'prepare') {
  parent: emailService
  name: domainName
  location: 'global'
  tags: tags
  properties: {
    domainManagement: 'CustomerManaged'
    userEngagementTracking: 'Disabled'
  }
}

// link では登録済みの状態を読み直す。DNS、検証値、接続文字列はテンプレートの入出力に含めない。
resource registeredEmail 'Microsoft.Communication/emailServices@2026-03-18' existing = {
  name: emailServiceName
}

resource registeredDomain 'Microsoft.Communication/emailServices/domains@2026-03-18' existing = {
  parent: registeredEmail
  name: domainName
}

var states = registeredDomain.properties.?verificationStates
var checks = [
  registeredEmail.properties.dataLocation == dataLocation
  registeredDomain.properties.domainManagement == 'CustomerManaged'
  states.?Domain.?status == 'Verified'
  states.?SPF.?status == 'Verified'
  states.?DKIM.?status == 'Verified'
  states.?DKIM2.?status == 'Verified'
]

resource mail 'Microsoft.Communication/communicationServices@2026-03-18' = if (phase == 'link') {
  name: communicationServiceName
  location: 'global'
  tags: tags
  properties: {
    dataLocation: dataLocation
    disableLocalAuth: true
    linkedDomains: phase == 'prepare' ? [] : (contains(checks, false) ? fail('Verify the domain, SPF, DKIM and DKIM2 and use the same data location before linking.') : [registeredDomain.id])
  }
}

// DoNotReply はドメインの標準アドレス。追加アドレスの作成はリンク成功後に限る。
resource customSender 'Microsoft.Communication/emailServices/domains/senderUsernames@2026-03-18' = if (phase == 'link' && toLower(senderUsername) != 'donotreply') {
  parent: registeredDomain
  name: senderUsername
  properties: {
    username: senderUsername
  }
  dependsOn: [mail]
}
