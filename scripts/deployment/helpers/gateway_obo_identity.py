"""Graph OBOのクライアント認証を、基盤の専用マネージドIDへ結び付ける。"""
from uuid import UUID

from .configuration import entra_app_separation_enabled


def _guid(value):
    parsed = UUID(value)
    if parsed.int == 0 or str(parsed) != value.casefold():
        raise ValueError
    return str(parsed)


def deployment_settings(config, state):
    """選択した基盤が払い出したIDだけをGraph OBOの配備へ渡す。"""
    if not entra_app_separation_enabled(config):
        return {}
    tenant = config["tenantId"]
    app = config['gateway']['authentication']['entra']['audience']
    try:
        if (state['subscriptionId'] != config['subscriptionId']
                or state['resourceStem'] != config['resourceStem']
                or state['tenantId'] != tenant):
            raise ValueError
        identity = state['outputs']['gatewayFoundation']['graphOboIdentity']
        expected = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['id']}"
                    f"/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-{config['resourceStem']}-graph-obo")
        if identity['id'].casefold() != expected.casefold():
            raise ValueError
        return {'tenantId': _guid(tenant), 'clientId': _guid(app),
                'managedIdentityResourceId': expected, 'managedIdentityClientId': _guid(identity['clientId']),
                'managedIdentityPrincipalId': _guid(identity['principalId'])}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError('Load the selected foundation Graph OBO identity and register its federation on the API application') from None


def runtime_environment(settings):
    """Brokerの配備と稼働リビジョンの照合に使う値を返す。"""
    if not settings:
        return {}
    return {'BROKER_OBO_TENANT_ID': settings['tenantId'], 'BROKER_OBO_CLIENT_ID': settings['clientId'],
            'BROKER_OBO_MANAGED_IDENTITY_CLIENT_ID': settings['managedIdentityClientId']}
