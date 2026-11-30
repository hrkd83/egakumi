#!/usr/bin/env python3
"""APIMの本人接続プロバイダーを準備し、Entraのフェデレーション設定を確認する。"""
from __future__ import annotations

import os
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    os.environ['AZURE_LOGGING_ENABLE_LOG_FILE'] = 'false'

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from uuid import UUID

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deployment.helpers.credential_provider_federation import PROVIDER_API, provider_properties, read_provider_federation
from deployment.helpers.credential_pools import physical_providers
from deployment.lifecycle import DeploymentError, run
from operations.common import OperationContext, OperationError


ENTRA_CREDENTIAL_LIMIT = 20
AUDIENCE = 'api://AzureADTokenExchange'


def provider_inventory(config):
    providers = physical_providers(config)
    if not providers or not any(item['sourceName'] == 'graph-delegated' for item in providers):
        raise ValueError('Register the Graph application and configure its Credential Manager provider before preparing federation')
    counts = Counter(item['clientId'].casefold() for item in providers)
    if max(counts.values()) > ENTRA_CREDENTIAL_LIMIT:
        raise ValueError('An Entra application cannot be configured for more than 20 Credential Manager providers')
    return providers


def federation_inventory(context, providers, *, create):
    apim_id = context.service_id('apim')
    apim = context.verify_resource(apim_id, '2024-05-01', 'Microsoft.ApiManagement/service')
    if (apim.get('properties', {}).get('virtualNetworkType') != 'Internal'
            or not apim.get('identity', {}).get('principalId')):
        raise ValueError('The selected internal APIM and its system-assigned identity must be ready')
    apim_name = apim_id.rsplit('/', 1)[1]
    rows = []
    to_create = []
    for provider in providers:
        resource = apim_id + '/authorizationProviders/' + provider['name']
        observed = context.request('GET', resource, PROVIDER_API)
        if create and observed.get('statusCode') == 404:
            to_create.append((resource, provider))
            continue
        if observed.get('statusCode') != 200:
            raise ValueError('A required Credential Manager provider could not be read')
        rows.append(_read_federation(context, provider, apim_id))
    for resource, provider in to_create:
        response = context.request('PUT', resource, PROVIDER_API,
                                   {'properties': provider_properties(provider, apim_name)},
                                   headers={'If-None-Match': '*'})
        if response.get('statusCode') not in (200, 201):
            raise ValueError('APIM did not confirm provider creation. Read the current state before retrying')
        rows.append(_read_federation(context, provider, apim_id))
    return sorted(rows, key=lambda row: row['providerName'])


def _read_federation(context, provider, apim_id):
    return {'providerName': provider['name'], 'clientId': provider['clientId'].casefold(),
            **read_provider_federation(provider, apim_id, context.transport)}


def expected_credentials(config, state, rows):
    """APIMと基盤が発行した信頼だけを、登録済みのアプリに結び付ける。"""
    auth = config['gateway']['authentication']
    outputs = state['outputs']
    issuer = f'https://login.microsoftonline.com/{config["tenantId"]}/v2.0'
    identities = (
        (auth['entra']['audience'], outputs['gatewayFoundation']['graphOboIdentity']),
        (auth['credentialLogin']['identity']['clientId'], outputs['gatewayFoundation']['credentialOidcIdentity']),
        (config['portal']['authentication']['clientId'], outputs['portal']['authIdentity']),
    )
    expected = defaultdict(set)
    for client, identity in identities:
        principal = UUID(identity['principalId'])
        if not principal.int:
            raise ValueError('A required federation identity is missing from the foundation deployment')
        expected[client.casefold()].add((issuer, str(principal), AUDIENCE))
    for row in rows:
        if row['issuer'] != issuer or row['audience'] != AUDIENCE or not row['subject']:
            raise ValueError('APIM returned a federation binding outside the selected Entra tenant')
        expected[row['clientId']].add((row['issuer'], row['subject'], row['audience']))
    if any(len(values) > ENTRA_CREDENTIAL_LIMIT for values in expected.values()):
        raise ValueError('The selected application exceeds the Entra federated credential limit')
    return expected


def registered_apps(config, client_ids, *, execute=run):
    """現在のCLIテナントに属する、シークレットレスの登録だけを返す。"""
    account = execute(['az', 'account', 'show', '-o', 'json'])
    if (str(account.get('tenantId', '')).casefold() != config['tenantId'].casefold()
            or str(account.get('id', '')).casefold() != config['subscriptionId'].casefold()):
        raise ValueError('Sign in to the Azure subscription and Entra tenant recorded in the selected configuration')
    apps = {}
    for client_id in client_ids:
        app = execute(['az', 'ad', 'app', 'show', '--id', client_id, '-o', 'json'])
        if (str(app.get('appId', '')).casefold() != client_id or app.get('signInAudience') != 'AzureADMyOrg'
                or app.get('passwordCredentials') != [] or app.get('keyCredentials') != []):
            raise ValueError('Each application must belong to this tenant and use federation without client secrets or certificates')
        apps[client_id] = app['id']
    return apps


def verify_entra(config, expected, *, execute=run):
    apps = registered_apps(config, expected, execute=execute)
    for client_id, credentials in expected.items():
        registered = execute(['az', 'ad', 'app', 'federated-credential', 'list', '--id', apps[client_id], '-o', 'json'])
        if not isinstance(registered, list) or any(len(item.get('audiences', [])) != 1 for item in registered):
            raise ValueError('The registered federated credentials could not be verified')
        existing = {(item['issuer'], item['subject'], item['audiences'][0]) for item in registered}
        if existing != credentials or len(registered) != len(existing):
            raise ValueError('The application federated credentials differ from the selected Azure identities')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--execute', action='store_true')
    mode.add_argument('--verify', action='store_true')
    args = parser.parse_args(argv)
    try:
        context = OperationContext.load(args.config)
        if not args.execute and not args.verify:
            print(json.dumps({'status': 'planned', 'providers': len(provider_inventory(context.config))}))
            return 0
        with context.locked():
            context = OperationContext.load(args.config)
            providers = provider_inventory(context.config)
            expected_credentials(context.config, context.state, [])
            if args.execute:
                registered_apps(context.config, sorted({provider['clientId'].casefold() for provider in providers}))
            rows = federation_inventory(context, providers, create=args.execute)
            expected = expected_credentials(context.config, context.state, rows)
            if args.verify:
                verify_entra(context.config, expected)
            target = context.workspace.state / 'credential-provider-federation.json'
            context.save_private(target, {'tenantId': context.config['tenantId'],
                                          'apimId': context.service_id('apim'), 'providers': rows,
                                          'entraFederationVerified': args.verify}, overwrite=True)
        print(json.dumps({'status': 'verified' if args.verify else 'providers-ready', 'providers': len(rows)}))
        return 0
    except (DeploymentError, OperationError, KeyError, TypeError, ValueError, OSError) as error:
        print(str(error) if isinstance(error, (OperationError, ValueError)) else
              'Could not complete federation preparation for the selected environment', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
