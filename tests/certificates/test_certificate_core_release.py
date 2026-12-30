"""基盤構築時の証明書の初回発行と公開順序を、合成状態・応答で確認する。"""
from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from tests.support.lifecycle_fixtures import ScriptedTransport, fixture, normalize_configuration
from deployment import lifecycle
from deployment.helpers import payload_audit
from deployment.helpers.apim_naming import apim_name
from deployment.helpers.tags import resource_tags
from deployment.helpers.portal_gateway import gateway_id


class CertificateCoreReleaseTests(unittest.TestCase):
    def setUp(self):
        self.config = normalize_configuration(fixture())
        self.outputs = {
            'certificateBootstrap': {'certificateSecretUri': 'https://vault.example.com/secrets/tls/'},
            'gatewayPlan': {},
            'ingressMonitoringPlan': {},
            'ingressSecrets': {'enabled': False},
            'endpoints': {'foundryLanguage': 'https://backend.example.com', 'public': ''},
        }
        self.gateway = {
            'id': gateway_id(self.config),
            'publicUrl': 'https://' + self.config['gateway']['publicHostName'],
        }
        self.issued = {'tls': {'status': 'issued'}, 'imageDigest': 'sha256:' + 'a' * 64}
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve()
        self.workspace = mock.Mock(params=self.path / 'params.local.json', state=self.path)

    def finish(self, *, issuance_error=False, backend_config_error=False, audit_enabled=False, audit_health_error=False):
        events = []
        # 監視経路の照合は基盤の事前確認で完了する。証明書の発行時には追加照会しない。
        transport = ScriptedTransport([])
        if audit_enabled:
            self.outputs["payloadAuditBootstrap"] = {"plan": {}}

        def checkpoint(*args):
            events.append('published-state' if args[1]['ingressSecrets']['enabled'] else 'prepared-state')

        def issue(*args, **kwargs):
            events.append('issue')
            if issuance_error:
                raise ValueError('Job pending')
            return self.issued

        def payload_workloads(*args, **kwargs):
            events.append('audit-workloads')
            return {'relayDigest': 'sha256:' + 'b' * 64, 'plan': {}}

        def audit_health(*args, **kwargs):
            if audit_enabled:
                events.append('audit-backend')
                if audit_health_error:
                    raise ValueError('Audit backend probe pending')

        def backend_configuration(*args, **kwargs):
            events.append('appgw-backend-config')
            if backend_config_error:
                raise ValueError('App Gateway HTTPS backend configuration is invalid')

        with mock.patch.object(lifecycle, 'local_paths', return_value=self.workspace), \
             mock.patch.object(lifecycle, 'state_from_outputs', return_value={}), \
             mock.patch('operations.common.OperationContext') as context, \
             mock.patch.object(lifecycle, '_save_deployment_state', side_effect=checkpoint), \
             mock.patch.object(lifecycle, '_require_windows_management_ready'), \
             mock.patch.object(lifecycle, 'ensure_management_patch_logs'), \
             mock.patch.object(lifecycle, 'verify_core_network_after_deployment'), \
             mock.patch('deployment.helpers.payload_capture.ensure_capture',
                        side_effect=lambda *args, **kwargs: events.append('capture')), \
             mock.patch('deployment.helpers.certificate_jobs.complete_initial_certificates', side_effect=issue), \
             mock.patch.object(lifecycle, 'deploy_public_ingress',
                               side_effect=lambda *args: events.append('appgw') or self.gateway), \
             mock.patch.object(lifecycle, 'require_appgw_backend_tls_ready', side_effect=backend_configuration), \
             mock.patch("deployment.helpers.payload_audit.deploy_workloads", side_effect=payload_workloads), \
             mock.patch.object(lifecycle, "require_audit_backend_healthy", side_effect=audit_health), \
             mock.patch.object(lifecycle, 'verify_apim_endpoint',
                               side_effect=lambda *args, **kwargs: events.append('ingress-settings') or {}), \
             mock.patch.object(lifecycle, 'finish_public_dns',
                               side_effect=lambda *args: events.append('public-dns') or {'status': 'configured'}), \
             mock.patch.object(lifecycle, 'protected_json'):
            context.return_value.locked.return_value = nullcontext()
            if issuance_error:
                with self.assertRaisesRegex(ValueError, 'Job pending'):
                    lifecycle.finish_certificate_core(self.config, self.outputs, transport, 'test', '')
            elif audit_health_error:
                with self.assertRaisesRegex(ValueError, 'Audit backend probe pending'):
                    lifecycle.finish_certificate_core(self.config, self.outputs, transport, 'test', '')
            elif backend_config_error:
                with self.assertRaisesRegex(ValueError, 'App Gateway HTTPS backend configuration'):
                    lifecycle.finish_certificate_core(self.config, self.outputs, transport, 'test', '')
            else:
                final, dns = lifecycle.finish_certificate_core(self.config, self.outputs, transport, 'test', '')
                self.assertTrue(final['ingressSecrets']['enabled'])
                self.assertEqual(final['endpoints']['public'], self.gateway['publicUrl'])
                self.assertEqual(final['certificateBootstrap']['imageDigest'], self.issued['imageDigest'])
                self.assertEqual(dns['status'], 'configured')
        self.assertEqual(transport.calls, [])
        return events

    def test_certificate_registry_preflight_preserves_stricter_existing_configuration(self):
        config = self.config
        name = "cr" + config["resourceStem"].replace("-", "") + "app"
        registry_id = (f"/subscriptions/{config['subscriptionId']}/resourceGroups/{config['resourceGroupNames']['svc']}"
                       f"/providers/Microsoft.ContainerRegistry/registries/{name}")
        transport = mock.Mock()
        transport.request.return_value = {"statusCode": 404, "body": None}
        lifecycle.require_certificate_registry_ready(config, transport)
        transport.request.assert_called_once_with("GET", registry_id + "?api-version=2025-11-01")

        registry = {"id": registry_id, "sku": {"name": "Premium"}, "tags": {
            "azd-product": config["productName"], "azd-env-name": config["environmentName"]}, "properties": {
            "publicNetworkAccess": "Disabled", "networkRuleBypassOptions": "None", "adminUserEnabled": False,
            "dataEndpointEnabled": True, "anonymousPullEnabled": False, "roleAssignmentMode": "AbacRepositoryPermissions",
            "policies": {"azureADAuthenticationAsArmPolicy": {"status": "enabled"}}}}
        transport.request.return_value = {"statusCode": 200, "body": registry}
        lifecycle.require_certificate_registry_ready(config, transport)
        registry["properties"]["roleAssignmentMode"] = "LegacyRegistryPermissions"
        with self.assertRaisesRegex(lifecycle.DeploymentError, "private registry"):
            lifecycle.require_certificate_registry_ready(config, transport)
        registry["tags"]["azd-product"] = "another-product"
        with self.assertRaisesRegex(lifecycle.DeploymentError, "selected environment"):
            lifecycle.require_certificate_registry_ready(config, transport)
        self.assertTrue(all(call.args[0] == "GET" for call in transport.request.call_args_list))

    def test_only_new_secret_role_propagation_is_eligible_for_ingress_retry(self):
        role = {"code": "UserAssignedIdentityDoesNotHaveGetPermissionOnKeyVault"}
        invalid = {"code": "KeyVaultHasRestrictedAccess"}
        self.assertTrue(lifecycle.waiting_for_appgw_certificate_role(
            {"code": "DeploymentFailed", "details": [{"code": "ResourceDeploymentFailure", "details": [role]}]}))
        self.assertFalse(lifecycle.waiting_for_appgw_certificate_role(
            {"code": "DeploymentFailed", "details": [role, invalid]}))

    def test_role_retry_rechecks_the_original_ingress_before_resubmitting(self):
        plan = {'keyVaultCertificateSecretId': self.outputs['certificateBootstrap']['certificateSecretUri'],
                'publicIpId': 'fixture', 'publicIpAddress': '*********'}
        self.outputs['gatewayPlan'] = plan
        gateway = {**self.gateway, 'publicIpId': plan['publicIpId'], 'publicIp': plan['publicIpAddress']}
        target = lifecycle.public_ingress_deployment_id(self.config)
        failed = {'id': target, 'tags': {'azd-env-name': self.config['environmentName']}, 'properties': {
            'mode': 'Incremental', 'provisioningState': 'Failed',
            'error': {'code': 'UserAssignedIdentityDoesNotHaveGetPermissionOnKeyVault'},
            'parameters': {'gatewayPlan': {'value': plan}, 'ingressMonitoringPlan': {'value': {}}}}}
        succeeded = {'id': target, 'properties': {'provisioningState': 'Succeeded',
                                                  'outputs': {'gateway': {'value': gateway}}}}
        alternatives = [
            {**failed, 'id': target + '-other'},
            {**failed, 'tags': {'azd-env-name': 'other'}},
            *[{**failed, 'properties': {**failed['properties'], **change}} for change in (
                {'mode': 'Complete'}, {'provisioningState': 'Running'},
                {'error': {'code': 'KeyVaultHasRestrictedAccess'}}, {'parameters': {}},
                {'parameters': {**failed['properties']['parameters'], 'gatewayPlan': {'value': {}}}},
                {'parameters': {**failed['properties']['parameters'], 'ingressMonitoringPlan': {'value': {'other': True}}}},
            )],
        ]
        for current in (failed, *alternatives):
            transport = mock.Mock()
            transport.request.side_effect = [
                {'statusCode': 404}, {'statusCode': 202}, {'statusCode': 200, 'body': failed},
                {'statusCode': 200, 'body': current}, {'statusCode': 202}, {'statusCode': 200, 'body': succeeded},
            ]
            with self.subTest(same=current is failed), mock.patch.object(lifecycle, 'run', return_value={}), \
                 mock.patch.object(lifecycle, '_firewall_ca') as ca:
                ca.return_value.ingress_root.return_value = 'initial'
                args = self.config, self.outputs, transport, 'a' * 128, 'initial'
                if current is failed:
                    self.assertEqual(lifecycle.deploy_public_ingress(*args, sleep=mock.Mock()), gateway)
                    self.assertEqual(ca.return_value.ingress_root.call_args, mock.call('initial', initial_role_retry=plan))
                else:
                    with self.assertRaisesRegex(lifecycle.DeploymentError, 'original Gateway'):
                        lifecycle.deploy_public_ingress(*args, sleep=mock.Mock())
                writes = [call for call in transport.request.call_args_list if call.args[0] == 'PUT']
                self.assertEqual(len(writes), 2 if current is failed else 1)

    def test_only_owned_provisional_ingress_can_resume_the_native_hook(self):
        config, outputs = self.config, self.outputs
        state = {key: config[key] for key in ('subscriptionId', 'tenantId', 'resourceStem', 'resourceGroupNames')}
        state.update(apimInstanceId=lifecycle.apim_instance_id(config), gatewayPlan=outputs['gatewayPlan'],
                     ingressMonitoringPlan=outputs['ingressMonitoringPlan'])
        state_path = self.path / 'public-ingress-pending.json'
        state_path.touch()
        lifecycle.protect_new_path(state_path)
        state_path.write_text(json.dumps(state), encoding='utf-8')
        self.workspace.checked.side_effect = lambda path: path
        operation = {
            'id': lifecycle.public_ingress_deployment_id(config),
            'tags': {'azd-env-name': config['environmentName']},
            'properties': {'provisioningState': 'Failed',
                           'parameters': {key: {'value': outputs[key]} for key in ('gatewayPlan', 'ingressMonitoringPlan')}},
        }
        appgw = {'id': self.gateway['id'],
                 'tags': {'azd-env-name': config['environmentName'], 'azd-product': config['productName']},
                 'properties': {'provisioningState': 'Failed'}}
        with mock.patch.object(lifecycle, 'local_paths', return_value=self.workspace), \
             mock.patch.object(lifecycle, 'require_appgw_backend_tls_ready', side_effect=ValueError('TLS gate')):
            transport = mock.Mock()
            transport.request.side_effect = [{'statusCode': 200, 'body': operation}, {'statusCode': 200, 'body': appgw}]
            self.assertTrue(lifecycle.require_core_appgw_ready(config, transport)['certificateReleasePending'])
            operation['properties'].update(mode='Incremental',
                                           error={'code': 'UserAssignedIdentityDoesNotHaveGetPermissionOnKeyVault'})
            transport.request.side_effect = [{'statusCode': 200, 'body': operation}, {'statusCode': 200, 'body': appgw}]
            with mock.patch.object(lifecycle, 'verify_fixed_nsg_before_deployment'):
                self.assertEqual(lifecycle.verify_core_network_before_deployment(config, transport), outputs['gatewayPlan'])
            appgw['tags']['azd-product'] = 'another-product'
            transport.request.side_effect = [{'statusCode': 200, 'body': operation}, {'statusCode': 200, 'body': appgw}]
            with self.assertRaisesRegex(ValueError, 'TLS gate'):
                lifecycle.require_core_appgw_ready(config, transport)

    def test_public_dns_follows_owned_issuance_and_gateway_configuration(self):
        self.assertEqual(self.finish(), ['prepared-state', 'issue', 'appgw',
                                         'appgw-backend-config', 'ingress-settings', 'public-dns', 'published-state'])

    def test_public_dns_waits_for_deployed_audit_backend(self):
        self.assertEqual(self.finish(audit_enabled=True), [
            'prepared-state', 'capture', 'issue', 'audit-workloads', 'prepared-state',
            'appgw', 'appgw-backend-config', 'audit-backend', 'ingress-settings', 'public-dns', 'published-state',
        ])

    def test_audit_workloads_verify_the_route_returned_by_azure(self):
        config, outputs = self.config, self.outputs
        stem = config['resourceStem']
        group = config['resourceGroupNames']['svc']
        app_scope = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{group}/providers/Microsoft.App"
        environment_name = f'cae-{stem}-audit'
        environment_id = f'{app_scope}/managedEnvironments/{environment_name}'
        index_environment_name = environment_name + '-index'
        monitor = config['resourceGroupNames']['monitor']
        index_scope = f"/subscriptions/{config['subscriptionId']}/resourceGroups/{monitor}/providers/Microsoft.App"
        index_environment_id = f'{index_scope}/managedEnvironments/{index_environment_name}'
        app_name, job_name = f'ca-{stem}-audit', f'caj-{stem}-audit-index'
        host = 'aud.aca.example.com'
        route_id = environment_id + '/httpRouteConfigs/aud'
        outputs['payloadAuditBootstrap'] = {'resourceGroup': group, 'indexResourceGroup': monitor, 'plan': {
            'tags': resource_tags(config, 'svc'), 'indexTags': resource_tags(config, 'monitor'),
            'location': config['location'], 'pullIdentityId': 'pull', 'eventHubName': 'payload-audit',
            'relay': {'id': 'relay'}, 'indexer': {'id': 'indexer'}, 'capacity': {'cpu': 1},
            'eventHubHost': 'hub.example.com', 'apimGatewayHost': apim_name(config) + '.azure-api.net',
            'storageUrl': 'https://storage.example.com/', 'eventHubNamespace': 'hub', 'replayDays': 1,
            'environmentName': environment_name, 'environmentId': environment_id,
            'indexEnvironmentName': index_environment_name, 'indexEnvironmentId': index_environment_id,
            'appName': app_name, 'jobName': job_name, 'registryServer': f"cr{stem.replace('-', '')}app.azurecr.io",
            'backendRouteName': 'aud', 'backendHost': host, 'defaultDomain': 'aca.example.com',
        }}
        outputs['gatewayPlan']['auditBackendHost'] = host
        plan = outputs['payloadAuditBootstrap']['plan']
        transport = mock.Mock()
        for doc, changes in ((outputs['payloadAuditBootstrap'], {'indexResourceGroup': group}),
                             (plan, {'indexEnvironmentId': environment_id + '-index'}),
                             (plan, {'indexTags': plan['tags']})):
            with (self.subTest(changes=changes), mock.patch.dict(doc, changes),
                  mock.patch.object(payload_audit, '_build_image') as build,
                  self.assertRaisesRegex(ValueError, 'configured Azure resources')):
                payload_audit.deploy_workloads(config, outputs, transport, mock.Mock(), self.workspace)
            build.assert_not_called()
            transport.request.assert_not_called()
        verified = {
            group: {'relayId': f'{app_scope}/containerApps/{app_name}', 'backendRouteId': route_id, 'backendHost': host},
            monitor: {'indexJobId': f'{index_scope}/jobs/{job_name}'},
        }
        deployments, writes = {}, []

        def request(method, path, body):
            identifier = path.split('?')[0]
            target = identifier.split('/resourceGroups/')[1].split('/')[0]
            if method == 'PUT':
                writes.append(target)
                args = body['properties']['parameters']
                self.assertEqual(set(args), {'plan', 'indexDigest' if target == monitor else 'relayDigest'})
                settings = args['plan']['value']
                field = 'indexEnvironmentId' if target == monitor else 'environmentId'
                self.assertEqual(settings[field], plan[field])
                if target == group:
                    relay_id = verified[group]['relayId']
                    image = settings['registryServer'] + '/gateway-audit-relay@' + args['relayDigest']['value']
                    enabled = settings['responsesWebSocketEnabled']
                    self.assertIs(enabled, config.get('gateway', {}).get('responsesWebSocketEnabled', False))
                    deployments[relay_id] = {'id': relay_id, 'type': 'Microsoft.App/containerApps',
                        'tags': settings['tags'], 'properties': {'environmentId': environment_id,
                        'template': {'containers': [{'name': 'relay', 'image': image, 'env': [
                            {'name': 'APIM_GATEWAY_HOST', 'value': settings['apimGatewayHost']},
                            {'name': 'RESPONSES_WEBSOCKET_ENABLED', 'value': str(enabled).lower()}]}]}}}
                else:
                    self.assertNotIn('responsesWebSocketEnabled', settings)
                deployments[identifier] = {'id': identifier, 'properties': {'provisioningState': 'Succeeded',
                    'outputs': {key: {'value': value} for key, value in verified[target].items()}}}
            return {'statusCode': 200, 'body': deployments[identifier]} if identifier in deployments else {'statusCode': 404}

        transport.request.side_effect = request
        digests = {'relay': 'sha256:' + 'b' * 64, 'processor': 'sha256:' + 'c' * 64}
        def deploy():
            return payload_audit.deploy_workloads(config, outputs, transport, mock.Mock(), self.workspace)

        with (mock.patch.object(payload_audit, '_build_image', side_effect=lambda *args: digests[args[-1]]),
              mock.patch.object(lifecycle, 'run', side_effect=lambda args: {'module': Path(args[-2]).name})):
            deployed = deploy()
            self.assertEqual(deployed['backendRouteId'], route_id)
            self.assertEqual(deployed['indexJobId'], verified[monitor]['indexJobId'])
            self.assertEqual(writes, [group, monitor])
            writes.clear()
            deploy()
            self.assertEqual(writes, [])
            relay = deployments[verified[group]['relayId']]['properties']['template']['containers'][0]
            next(item for item in relay['env'] if item['name'] == 'APIM_GATEWAY_HOST')['value'] = 'other.example.com'
            deploy()
            self.assertEqual(writes, [group])
            writes.clear()
            with (mock.patch.dict(config, {'gateway': {'responsesWebSocketEnabled': True}, 'publishApis': True,
                                           'network': {'subnetPrefixes': {'pii': '203.0.113.0/26', 'relay': '203.0.113.64/26'}}}),
                  mock.patch('deployment.helpers.responses_endpoint.responses_socket_open', return_value=True)):
                with self.assertRaisesRegex(ValueError, 'Enable the PII relay'):
                    deploy()
                config['gateway']['piiRelayEnabled'] = True
                with (mock.patch('deployment.helpers.responses_catalog.resolve_websocket_configuration', return_value=config),
                      mock.patch('deployment.helpers.pii_platform.verify_pii_platform', return_value={'test': True}),
                      mock.patch('deployment.helpers.pii_routing.verify_routing') as verify):
                    deploy()
                    verify.assert_called_once_with(config, transport, {'test': True}, provision_socket=True, after=True)
            # 同じ配備名が過去に成功していても、稼働中の受付設定が異なれば適用し直す。
            deploy()
            self.assertEqual(writes, [group, group])
            writes.clear()
            digests['processor'] = 'sha256:' + 'd' * 64
            deploy()
            self.assertEqual(writes, [monitor])
            plan['replayDays'] += 1
            deploy()
            self.assertEqual(writes, [monitor, monitor])
            plan['capacity']['cpu'] = 2
            deploy()
            self.assertEqual(writes, [monitor, monitor, group])
            for target, field, wrong in ((group, 'backendRouteId', environment_id + '/httpRouteConfigs/different'),
                                         (group, 'backendHost', 'other.aca.example.com'),
                                         (monitor, 'indexJobId', f'{app_scope}/jobs/{job_name}')):
                deployments.clear()
                with (self.subTest(field=field), mock.patch.dict(verified[target], {field: wrong}),
                      self.assertRaisesRegex(ValueError, 'differ from the selected environment')):
                    deploy()

    def test_unhealthy_audit_backend_leaves_dns_pending(self):
        self.assertEqual(self.finish(audit_enabled=True, audit_health_error=True), [
            'prepared-state', 'capture', 'issue', 'audit-workloads', 'prepared-state',
            'appgw', 'appgw-backend-config', 'audit-backend',
        ])

    def test_pending_issuance_never_deploys_appgw_or_dns(self):
        self.assertEqual(self.finish(issuance_error=True), ['prepared-state', 'issue'])

    def test_invalid_gateway_backend_configuration_leaves_dns_pending(self):
        self.assertEqual(self.finish(backend_config_error=True),
                         ['prepared-state', 'issue', 'appgw', 'appgw-backend-config'])


if __name__ == '__main__':
    unittest.main()
