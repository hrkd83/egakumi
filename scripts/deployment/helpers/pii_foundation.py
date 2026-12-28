"""Verify the deployed private Cosmos account and partition before using or updating them."""
from deployment.arm_response import DeploymentError, require_success, same_azure_location
from .tags import resource_tags


def receipt_account_name(stem: str) -> str:
    return f'cosno-{stem}-pii'


def receipt_database_name(stem: str) -> str:
    return f'cosmos-{stem}-masking'


def verify_receipt_store(config, transport, *, require_ready):
    """既存の保存先を検査する。基盤配備では検証済みのアカウントだけを再利用する。"""
    kind = 'Microsoft.DocumentDB/databaseAccounts'
    resource = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['svc']}"
                f"/providers/{kind}/{receipt_account_name(config['resourceStem'])}")

    def read(identity):
        response = transport.request('GET', identity + '?api-version=2024-11-15')
        body = require_success(response, 'Read the selected PII receipt store', allowed=(200,) if require_ready else (200, 404))
        if response['statusCode'] == 404:
            return None
        if not isinstance(body, dict) or str(body.get('id', '')).casefold() != identity.casefold():
            raise DeploymentError('The PII receipt store differs from the selected resource')
        return body

    account = read(resource)
    if account is None:
        return False
    tags = account.get('tags') or {}
    properties = account.get('properties') or {}
    if (str(account.get('type', '')).casefold() != kind.casefold() or account.get('kind') != 'GlobalDocumentDB'
            or not same_azure_location(account.get('location'), config['location'])
            or tags.get('azd-env-name') != config['environmentName'] or tags.get('azd-product') != config['productName']
            or properties.get('provisioningState') != 'Succeeded' or properties.get('disableLocalAuth') is not True
            or properties.get('publicNetworkAccess') != 'Disabled'
            or not any(c.get('name') == 'EnableServerless' for c in properties.get('capabilities', []))):
        raise DeploymentError('The existing PII receipt account ownership, access or capacity mode differs')
    if not require_ready:
        # アカウントの再 PUT で Azure が補った設定を初期化しないよう、管理項目を先に照合する。
        locations = properties.get('locations')
        if (any(tags.get(k) != v for k, v in resource_tags(config, 'svc').items())
                or properties.get('databaseAccountOfferType') != 'Standard'
                or properties.get('disableKeyBasedMetadataWriteAccess') is not True
                or properties.get('minimalTlsVersion') != 'Tls12'
                or (properties.get('consistencyPolicy') or {}).get('defaultConsistencyLevel') != 'Session'
                or not isinstance(locations, list) or len(locations) != 1
                or not same_azure_location(locations[0].get('locationName'), config['location'])
                or locations[0].get('failoverPriority') != 0):
            raise DeploymentError('Review the existing PII receipt account before reusing its settings')
    database = receipt_database_name(config['resourceStem'])
    container = read(f'{resource}/sqlDatabases/{database}/containers/receipts')
    if container is not None:
        data = (container.get('properties') or {}).get('resource') or {}
        partition = data.get('partitionKey') or {}
        if (data.get('id') != 'receipts' or partition.get('paths') != ['/pk'] or partition.get('kind') != 'Hash'
                or partition.get('version') != 2 or data.get('defaultTtl') not in (None, -1)):
            raise DeploymentError('The existing PII container partition or retention differs from the receipt contract')
    return True
